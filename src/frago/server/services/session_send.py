"""把工作台中栏的一句话送进那场会话 —— 四家共用这一条判落点的路。

在这个模块出现之前，发送这条通道背后写死了一个 claude：会话编号原样交给 claude
driver、工作目录只从 claude 的 jsonl 里读。codex 与 opencode 的会话编号在 claude
那边根本不存在，发过去**不报错**——claude 拿 ``--session-id <编号>`` 当场开一场空
白新会话，人在页面上等来的是一句答非所问，原来那场会话一个字都没动。界面因此只
能在打字之前就把这两家闸死。

驱动层其实一直支持另外两家续接（``codex resume <id>`` / ``opencode -s <id>``，各自
driver 里都有 native 分支），缺的只是"告诉 runner 这个编号是哪一家的、当初跑在哪个
目录"。这个模块补的就是这一句：

- **哪一家**由 :func:`~frago.session.record_reader.detect_family` 判——与左栏清单、
  记录流用的是同一份判据，NEVER 在这里另写一套形状匹配。
- **哪个目录**各家先问各家的档案：claude 读 jsonl 首条记录的 ``cwd``，codex 读 rollout
  首行的 ``session_meta.cwd``，opencode 查会话行的 ``directory``，agy 查摘要库的
  ``workspace_uris``。
- **档案里读不到目录时按链兜底回退，不抛错拦截**：依次回退 frago 认领绑定账本
  （``~/.frago/{agy,codex,opencode}-sessions.json``）→ 调用方传入的 ``cwd_hint`` →
  用户主目录 ``str(Path.home())``。五家 CLI Agent 实测均支持跨目录续接会话上下文。

第四家 CoreAgent 判落点走同一条路，投喂换一条：它没有挂在 tmux 里的交互界面，一轮就是
一个进程，靠 ``--session-id`` 把上一场的记录读回来接上前文（见
:mod:`~frago.server.services.coreagent_runner`）。

分层：服务层。可以 import ``session/`` 与 ``agent_driver/``，NEVER import ``cli/``。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from frago.agent_driver.tmux_session import COLD_START_SEND_ERROR_KINDS, TmuxSendError
from frago.compat import strip_windows_drive_leading_slash
from frago.session import agy_store, codex_store, opencode_store, record_reader
from frago.session import claude_sessions as claude_svc
from frago.session import transcript_completion as tc
from frago.session.unified_record import RecordFamily

logger = logging.getLogger(__name__)

# 家族 → 驱动这一家的 agent driver key（``frago.agent_driver.drivers`` 里注册的名字）。
# 四家齐全：少一家就等于那一家的会话在页面上发不出去，而不是发错地方。
#
# **CoreAgent 不在这张表里。** 这张表说的是"哪一家 CLI 挂在 tmux 里等着被 send-keys"，
# 而 CoreAgent 没有可以挂着的交互界面——它是 frago 自己的 agent 循环，一轮就是一个进程。
# 它接着说话走另一条路（:mod:`~frago.server.services.coreagent_runner`）：把上一场的记录
# 读回来当记忆，重新起一个进程。所以它有落点、有目录，只是没有 driver key。
AGENT_TYPE_BY_FAMILY: dict[RecordFamily, str] = {
    "claude-code": "claude",
    "opencode": "opencode",
    "codex": "codex",
    "agy": "agy",
}

#: CoreAgent 那一家在落点里的 agent 名。不是 driver key（没有这个 driver），只是让日志
#: 与页面上那一格有个名字可说。
COREAGENT_AGENT = "coreagent"


class SessionNotResumable(LookupError):
    """这一家的会话只能回看，接不上话。

    单立一档而不是让 :data:`AGENT_TYPE_BY_FAMILY` 抛 KeyError：后者在页面上是一个没头
    没脑的 500，人只知道"发失败了"，不知道这件事本来就做不到。
    """


class SessionGone(LookupError):
    """这场会话的记录已经不在了（被用户删了 / 库里查不到），续不上。

    这一档 MUST 单独存在：驱动层遇到"续接目标不存在"会自愈成裸起一个新会话，那正是
    页面上最不该发生的事——人以为在跟原来那场说话，实际开了新的一场。
    """


class HarnessReclaimForbiddenError(RuntimeError):
    """Guard 2：借住终端禁止执行整窗销毁或强制回收，必须拒绝并保留草稿与旧队列。"""


@dataclass(frozen=True)
class SendTarget:
    """一次投喂的落点：驱动哪一家、在哪个目录续接。"""

    session_id: str
    family: RecordFamily
    agent_type: str
    cwd: str | None
    """起会话用的工作目录。只有"档案里还没有记录的新会话"才允许为 None，
    那时由调用方给的起始目录决定（给不出就退回家目录）。"""

    is_new: bool
    """这个编号在档案里还没有任何记录——即外部/页面先 mint 的新 uuid。
    无记录的裸 uuid 一律交由内置保底的 CoreAgent 新建接管，不再假定本机装了 claude。"""


def _claude_cwd(session_id: str) -> str | None:
    """从这场 claude 会话的 jsonl 里读出 cwd，供 resume 重建时落回原目录。

    读不到返回 None（会话还不存在，或档案损坏），调用方据此判断这是不是一场新会话。
    只读首批记录里的 cwd 字段，不整读几十 MB 的流水账。
    """
    return _recorded_cwd(tc.locate_transcript(session_id))


def _coreagent_cwd(session_id: str) -> str | None:
    """这场 CoreAgent 会话当初跑在哪个目录。

    记录的形状与 claude 那一套一样，只是躺在 CoreAgent 自己的根目录下，所以读法共用。
    若首轮刚起、还没有落盘带 ``cwd`` 的行，则向常驻进程表问一眼。
    """
    from frago.server.services import coreagent_runner
    from frago.session import coreagent_store

    return _recorded_cwd(coreagent_store.find_session_file(session_id)) or coreagent_runner.live_cwd(
        session_id
    )


def _recorded_cwd(path: Path | None) -> str | None:
    """记录里第一处写着的工作目录。没有记录、或者记录里一行都没写就返回 None。"""
    if path is None:
        return None
    with contextlib.suppress(OSError), open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            cwd = record.get("cwd")
            if cwd:
                return str(cwd)
    return None


def _fallback_cwd(*candidates: str | None) -> str:
    """按优先级挑第一个非空工作目录；全部为空时兜底回退到 ``str(Path.home())``。

    五种 CLI Agent（claude / codex / opencode / agy / frago-core）实测均支持跨目录恢复会话上下文
    （见 ``20261104-cli-resume-cwd-experiment``）；当原记录或摘要库里的目录字段缺失或被清空时，
    依次回退：原记录目录 → frago 认领账本目录 → 调用方传入的 ``cwd_hint`` → ``str(Path.home())``，
    彻底去掉「读不到工作目录不能续接」的报错拦截。
    """
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return strip_windows_drive_leading_slash(candidate.strip())
    return str(Path.home())


def resolve_target(session_id: str, *, cwd_hint: str | None = None) -> SendTarget:
    """判出这个会话编号该由哪一家驱动、在哪个目录续接。

    已经有目录记录的会话优先以档案或认领账本里记着的目录为准，不让页面传来的 ``cwd_hint``
    覆盖已记录目录；当原记录和认领账本都读不到目录时，依次回退到 ``cwd_hint`` 与
    ``str(Path.home())``。

    抛 :class:`~frago.session.record_reader.UnknownSessionFamily`（编号为空）、
    :class:`SessionNotResumable`（这一家的会话只能回看）、:class:`SessionGone`（记录没了）。
    """
    sid = session_id.strip()
    if not sid:
        raise record_reader.UnknownSessionFamily(f"会话编号 {session_id!r} 不属于已知的任何一家")

    try:
        family = record_reader.detect_family(sid)
    except record_reader.UnknownSessionFamily:
        # 既不是 ses_ / core_ 前缀，也不是 36 位 UUID（例如人在地址栏随手写的 session=1），
        # 且盘上还没有记录：交给唯一保底内置的 CoreAgent 以该编号新建会话。
        live = _coreagent_cwd(sid)
        if live:
            return SendTarget(sid, "coreagent", COREAGENT_AGENT, live, is_new=False)
        return SendTarget(sid, "coreagent", COREAGENT_AGENT, cwd_hint, is_new=True)

    if family == "coreagent":
        from frago.session import coreagent_store

        has_file = coreagent_store.find_session_file(sid) is not None
        recorded = _coreagent_cwd(sid)
        if (recorded is None or not recorded.strip()) and not has_file:
            return SendTarget(sid, family, COREAGENT_AGENT, cwd_hint, is_new=True)
        return SendTarget(
            session_id,
            family,
            COREAGENT_AGENT,
            _fallback_cwd(recorded, cwd_hint),
            is_new=False,
        )

    agent_type = AGENT_TYPE_BY_FAMILY.get(family)
    if agent_type is None:
        raise SessionNotResumable(
            f"{family} 的会话只能回看，接不上话：它每次运行都是一个跑完就退出的进程，"
            "没有续接这回事"
        )

    if family == "claude-code":
        from frago.ontology.runtime import is_kernel_disabled

        transcript = tc.locate_transcript(session_id)
        if transcript is not None:
            if is_kernel_disabled("claude"):
                raise SessionNotResumable(
                    "Claude Code 当前已临时禁用，历史会话仅支持只读查阅，无法续聊"
                )
            recorded = _recorded_cwd(transcript)
            return SendTarget(
                session_id,
                family,
                agent_type,
                _fallback_cwd(recorded, cwd_hint),
                is_new=False,
            )
        # 历史已同步落盘在 ~/.frago/sessions/claude/<sid> 或 claude-misc/<sid> 的也属于历史 Claude 会话
        if is_kernel_disabled("claude"):
            import os

            raw_home = os.environ.get("FRAGO_HOME", "").strip()
            frago_home = Path(raw_home).expanduser() if raw_home else (Path.home() / ".frago")
            for bucket in ("claude", "claude-misc"):
                d = frago_home / "sessions" / bucket / session_id
                if d.is_dir() or (d / "raw.jsonl").is_file():
                    raise SessionNotResumable(
                        "Claude Code 当前已临时禁用，历史会话仅支持只读查阅，无法续聊"
                    )
        live = _coreagent_cwd(session_id)
        if live:
            return SendTarget(session_id, "coreagent", COREAGENT_AGENT, live, is_new=False)
        return SendTarget(session_id, "coreagent", COREAGENT_AGENT, cwd_hint, is_new=True)

    if family == "codex":
        meta = codex_store.session_meta(session_id)
        if meta is None:
            raise SessionGone(f"codex 那边找不到会话 {session_id} 的记录，续不上")
        directory = _fallback_cwd(meta.cwd, codex_store.bound_directory(session_id), cwd_hint)
        return SendTarget(session_id, family, agent_type, directory, is_new=False)

    if family == "agy":
        # agy 的转录文件就是它这一场的记录；目录优先取摘要库 workspace_uris 及认领账本，
        # 缺失时回退 cwd_hint / Path.home()。
        if not agy_store.conversation_exists(session_id):
            raise SessionGone(f"agy 那边找不到会话 {session_id} 的转录，续不上")
        directory = _fallback_cwd(agy_store.session_directory(session_id), cwd_hint)
        return SendTarget(session_id, family, agent_type, directory, is_new=False)

    # opencode
    if not opencode_store.session_exists(session_id):
        raise SessionGone(f"opencode 库里没有会话 {session_id}，续不上")
    directory = _fallback_cwd(opencode_store.session_directory(session_id), cwd_hint)
    return SendTarget(session_id, family, agent_type, directory, is_new=False)


def _mark_ontology_turn_started(session_id: str, family: RecordFamily, *, origin: str = "web") -> None:
    """在投喂新一轮前同步推进本体状态机为 ``running``，清除前序遗留的 ``error``。"""
    import os

    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service
        from frago.session.store import DEFAULT_SESSION_STORE_PATH

        onto_svc = get_default_session_service()
        if (
            onto_svc.store.store_path != DEFAULT_SESSION_STORE_PATH
            or not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            onto_svc.start_turn(
                session_id,
                agent_kernel_id=family,
                origin=origin,
            )


def send(
    session_id: str,
    prompt: str,
    *,
    cwd_hint: str | None = None,
    timeout_s: float = 180.0,
    origin: str = "web",
    on_submitted: Callable[[], None] | None = None,
):
    """把一段提示词投进这场会话，返回激活态（阻塞：tmux + 轮询，调用方丢线程里跑）。

    新的 claude 会话顺手登记一次 ``register_webui_session``：会话编号是页面自己 mint
    的，claude 不会给它派 slug，扫描那一侧因此认不出"这场是人从网页开的"。
    """
    from frago.server.services.ui_session_runner import get_runner

    target = resolve_target(session_id, cwd_hint=cwd_hint)
    if target.is_new and cwd_hint and target.family == "claude-code":
        claude_svc.register_webui_session(session_id)
    with contextlib.suppress(Exception):
        from frago.server.services import stage_orchestrator

        stage_orchestrator.maybe_ensure_desktop_operator_speech(
            session_id, cwd=target.cwd or cwd_hint
        )
    logger.info(
        "webui send → session=%s family=%s agent=%s cwd=%s",
        session_id,
        target.family,
        target.agent_type,
        target.cwd,
    )
    if target.family == "coreagent":
        from frago.server.services import coreagent_runner
        from frago.server.services.ui_session_runner import _accepts_kw

        core_kwargs: dict[str, object] = {"cwd": target.cwd or str(Path.home())}
        if _accepts_kw(coreagent_runner.send, "surface"):
            core_kwargs["surface"] = "webui" if origin == "web" else origin
        if on_submitted is not None and _accepts_kw(coreagent_runner.send, "on_submitted"):
            core_kwargs["on_submitted"] = on_submitted
        return coreagent_runner.send(session_id, prompt, **core_kwargs)
    _mark_ontology_turn_started(session_id, target.family, origin=origin)
    from frago.server.services.ui_session_runner import _accepts_kw

    runner = get_runner()
    runner_kwargs: dict[str, object] = {
        "agent_type": target.agent_type,
        "cwd": target.cwd,
        "timeout_s": timeout_s,
    }
    if not target.is_new and _accepts_kw(runner.send, "require_existing_session"):
        runner_kwargs["require_existing_session"] = True
    if on_submitted is not None and _accepts_kw(runner.send, "on_submitted"):
        runner_kwargs["on_submitted"] = on_submitted
    return runner.send(
        session_id,
        prompt,
        **runner_kwargs,
    )


def send_queued(session_id: str, prompt: str, *, cwd_hint: str | None = None) -> str:
    """把一段话排给这场会话，**不等它答**：判完落点就返回，投喂在后台线程里做。

    给「人一边看 agent 干活一边追加一句」这种场合用：那一轮往往还要跑几十分钟，
    页面上的输入行等不起一个整轮；而 agent 的 TUI 本来就会把干活期间到达的话排队，
    等这一轮停下来接着处理。投喂本身与 :func:`send` 走同一条路，只是不在这里等。

    判落点（哪一家、哪个目录）仍在调用线程里做完：会话不存在 / 目录问不出这类拒绝
    必须当场回给页面，NEVER 收下再在后台静默失败。返回投喂线程的名字，便于日志对号。
    """
    from frago.server.services.ui_session_runner import get_runner

    target = resolve_target(session_id, cwd_hint=cwd_hint)
    if target.is_new and cwd_hint and target.family == "claude-code":
        claude_svc.register_webui_session(session_id)
    with contextlib.suppress(Exception):
        from frago.server.services import stage_orchestrator

        stage_orchestrator.maybe_ensure_desktop_operator_speech(
            session_id, cwd=target.cwd or cwd_hint
        )

    if target.family == "coreagent":
        from frago.agent_driver.pane_lock import pane_write_lock
        from frago.server.services import coreagent_runner
        from frago.server.services.ui_session_runner import _accepts_kw

        core_kwargs: dict[str, object] = {"cwd": target.cwd or str(Path.home())}
        if _accepts_kw(coreagent_runner.send_queued, "surface"):
            core_kwargs["surface"] = "webui"
        with pane_write_lock(session_id=session_id):
            return coreagent_runner.send_queued(session_id, prompt, **core_kwargs)
    _mark_ontology_turn_started(session_id, target.family)

    def _feed() -> None:
        try:
            get_runner().send(
                session_id,
                prompt,
                agent_type=target.agent_type,
                cwd=target.cwd,
                timeout_s=0.0,
            )
        except Exception:  # noqa: BLE001 — 后台投喂失败只能记日志，页面早已拿到「已排队」
            logger.warning("queued send to %s failed", session_id, exc_info=True)

    thread = threading.Thread(
        target=_feed, name=f"webui-queued-send-{session_id[:12]}", daemon=True
    )
    thread.start()
    logger.info("webui queued send → session=%s family=%s", session_id, target.family)
    return thread.name


def send_when_idle(
    session_id: str,
    prompt: str,
    *,
    landed: Callable[[], bool],
    confirm_s: float = 30.0,
    poll_s: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    propagate_hard_error: bool = False,
) -> Literal["landed", "handed", "not_now"]:
    """替别人往这场会话里投一段话：**会话空闲才送，送完看记录确认进去了**。

    给结对队友的消息与异步回传用，不给主人自己打的字用。两者差在出错之后谁看得见：主人在页面上
    打的话没进去，他当场就知道；队友或异步回传消息没进去，两边都以为送到了。2026-09-29 那次，
    :func:`send_queued` 在对方 agent 干活时把一条队友消息打进输入框，回车被吞，文字在
    输入框里停了四十分钟，最后跟主人自己打的一句拼成一条发言交了出去——
    对方 agent 分不清哪句是谁说的。

    - 会话在忙、或者输入框里已经有字 → ``not_now``，一个字都不打。
    - 空闲 → 投喂（tmux 打字回车或 CoreAgent stdin 写入），然后拿 ``landed`` 等这条发言
      真正落进会话记录里。等到了才返回 ``landed``；超时或进程未落盘即退出则返回 ``not_now``，
      绝不放行未落盘的假回执。
    """
    from frago.agent_driver.pane_lock import PaneLockTimeoutError, pane_write_lock
    from frago.server.services.ui_session_runner import get_runner

    target = resolve_target(session_id)
    lock_timeout = max(1.0, min(float(confirm_s), 15.0))
    try:
        with pane_write_lock(session_id=session_id, timeout_s=lock_timeout):
            if target.family == "coreagent":
                from frago.server.services import coreagent_runner, workbench_queue

                if coreagent_runner.busy(session_id):
                    return "not_now"
                if (
                    not workbench_queue.is_server_process()
                    and coreagent_runner.has_external_live_session(session_id)
                ):
                    return "not_now"
                try:
                    from frago.server.services.ui_session_runner import _accepts_kw

                    core_kwargs: dict[str, object] = {"cwd": target.cwd or str(Path.home())}
                    if _accepts_kw(coreagent_runner.send_queued, "surface"):
                        core_kwargs["surface"] = "webui"
                    coreagent_runner.send_queued(session_id, prompt, **core_kwargs)
                except (coreagent_runner.CoreAgentBusy, coreagent_runner.CoreAgentUnavailable):
                    return "not_now"

                start = clock()
                deadline = start + max(confirm_s, 0.5)
                while True:
                    if landed():
                        return "landed"
                    if (
                        clock() - start >= 1.0
                        and not coreagent_runner.running(session_id)
                        and coreagent_runner.queued_count(session_id) == 0
                    ):
                        return "landed" if landed() else "not_now"
                    if clock() >= deadline:
                        return "not_now"
                    sleep(poll_s)
            try:
                from frago.server.services.ui_session_runner import _accepts_kw

                runner = get_runner()
                submit_kwargs: dict[str, Any] = {
                    "landed": landed,
                    "agent_type": target.agent_type,
                    "cwd": target.cwd,
                }
                if _accepts_kw(runner.submit_when_idle, "confirm_s"):
                    submit_kwargs["confirm_s"] = confirm_s
                if not target.is_new and _accepts_kw(
                    runner.submit_when_idle, "require_existing_session"
                ):
                    submit_kwargs["require_existing_session"] = True
                outcome = runner.submit_when_idle(
                    session_id,
                    prompt,
                    **submit_kwargs,
                )
            except TmuxSendError as exc:
                err_kind = getattr(exc, "error_kind", "other")
                logger.warning(
                    "send_when_idle 遭遇驱动拒绝或忙态（session=%s, agent=%s, kind=%s）：%s",
                    session_id,
                    target.agent_type,
                    err_kind,
                    exc,
                )
                if err_kind in COLD_START_SEND_ERROR_KINDS:
                    raise
                if propagate_hard_error and err_kind in ("view_drifted", "submit_unconfirmed"):
                    raise
                return "not_now"
    except PaneLockTimeoutError:
        logger.debug("send_when_idle 物理窗格写锁被占（session=%s），延后重试", session_id)
        return "not_now"
    if outcome == "landed":
        _mark_ontology_turn_started(session_id, target.family)
    return outcome


# ── Gate 3/4：五内核统一发送、中断并原地续接的 runtime_ops 构建器 ─────────────


_USER_ERROR_CANONICAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"session_record_missing|SessionGone|原会话记录已不存在"
            r"|找不到会话.*(?:记录|转录)|库里没有会话"
            r"|No\s+conversation\s+found\s+with\s+session\s+ID"
            r"|No\s+saved\s+session\s+found\s+with\s+ID",
            re.IGNORECASE,
        ),
        "原会话记录已不存在或无法读取，已保留输入内容，请新建任务继续",
    ),
    (
        re.compile(
            r"startup_auth_or_trust_blocked|AuthWallError"
            r"|需要先完成登录授权或确认目录信任|完成登录或鉴权确认|目录信任"
            r"|Choose\s+working\s+directory\s+to\s+resume\s+this\s+session"
            r"|Quick\s+safety\s+check|Do\s+you\s+trust\s+the\s+contents"
            r"|Do\s+you\s+want\s+to\s+use\s+this\s+API\s+key|Bypass\s+Permissions\s+mode"
            r"|invalid\s+api\s+key|not\s+logged\s+in|authentication\s+failed",
            re.IGNORECASE,
        ),
        "代理需要先完成登录授权或确认目录信任，已保留输入内容，完成授权后再试",
    ),
    (
        re.compile(
            r"startup_process_exited|代理进程启动后立即退出|启动期早退",
            re.IGNORECASE,
        ),
        "代理进程启动后立即退出，已保留输入内容；请重试或查看服务日志后再试",
    ),
    (
        re.compile(r"Guard\s*2\s+violation|borrowed\s+terminal\s+MUST\s+NOT", re.IGNORECASE),
        "当前终端由外部窗口托管，不支持自动强行重启；请等待当前轮结束或在原终端手动停下后再发送。",
    ),
    (
        re.compile(r"切入代理分栏视图|偏离原对话视图|Agent\s+View", re.IGNORECASE),
        "当前终端画面已切离原对话（进入列表分栏或新建屏），已自动拦截投递以免误新建会话；请先恢复原对话终端后再重试。",
    ),
    (
        re.compile(r"正在(?:初始化或)?执行前台生成|暂不可输入", re.IGNORECASE),
        "会话终端正在处理上一条内容，暂不可输入；已保留原内容，可稍后重试或改用排队发送。",
    ),
    (
        re.compile(r"(?:消息|首句)投喂未落地", re.IGNORECASE),
        "消息已发送到终端但未确认进入当前对话记录，已清空输入框防止错发；请确认终端状态后再试。",
    ),
    (
        re.compile(r"进程在(?:首句)?投喂期间已意外退出", re.IGNORECASE),
        "会话终端进程在发送期间意外退出，消息未送达，请重试或重新打开会话。",
    ),
    (
        re.compile(r"Interrupt\s+reinjection\s+failed\s+to\s+land", re.IGNORECASE),
        "打断并原地重启后未能确认新消息送达会话，原排队任务与草稿已完整保留，请稍后重试。",
    ),
    (
        re.compile(r"same-session\s+continuity|can_resume_same_session", re.IGNORECASE),
        "当前会话尚未建立可恢复的上下文记录，无法中断后原地续接；请等待当前轮完成或新建会话。",
    ),
    (
        re.compile(r"\bSubtaskWorkerRole\b", re.IGNORECASE),
        "子任务执行角色无权跨会话发送或中断当前会话。",
    ),
    (
        re.compile(r"\bCallbackDeliveryProcess\b|\bCallbackInbox\b", re.IGNORECASE),
        "后台异步回执不能混入人工下一任务队列。",
    ),
    (
        re.compile(
            r"profiles\.json\s+unreadable|No such file or directory.*profiles\.json",
            re.IGNORECASE,
        ),
        "尚未配置可用模型连接，请先在设置页添加模型配置后再重试。",
    ),
)

_USER_ERROR_WORD_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[（(]\s*session\s*=\s*[^)）]+[)）]", re.IGNORECASE), ""),
    (re.compile(r"\bsession\s*=\s*[A-Za-z0-9_.:-]+\b", re.IGNORECASE), ""),
    (
        re.compile(
            r"\b(?:session_record_missing|startup_auth_or_trust_blocked|startup_process_exited"
            r"|submit_unconfirmed|view_drifted|TmuxSendError|TmuxStartupError|AuthWallError)\b",
            re.IGNORECASE,
        ),
        "",
    ),
    (re.compile(r"\bGuard\s*2\b", re.IGNORECASE), "安全保护规则"),
    (re.compile(r"\btmux\s+kill-session\b", re.IGNORECASE), "强制关闭外部终端"),
    (re.compile(r"\btmux\b", re.IGNORECASE), "终端窗口"),
    (re.compile(r"\babort_epoch\b", re.IGNORECASE), "中断序号"),
    (re.compile(r"\bblock_reason\b", re.IGNORECASE), "阻塞原因"),
    (re.compile(r"\bqueue_suspended\b", re.IGNORECASE), "队列已挂起"),
    (re.compile(r"\binject_locked\b", re.IGNORECASE), "会话切换锁定"),
    (re.compile(r"\bsingle_writer_locked\b", re.IGNORECASE), "会话写入锁定"),
    (re.compile(r"\btranscript\b", re.IGNORECASE), "会话记录"),
    (re.compile(r"\bjsonl\b", re.IGNORECASE), "记录文件"),
    (re.compile(r"\bbinding\b", re.IGNORECASE), "会话关联"),
    (re.compile(r"\bSubtaskWorkerRole\b", re.IGNORECASE), "子任务执行角色"),
    (re.compile(r"\bworker\b", re.IGNORECASE), "子任务"),
    (re.compile(r"\bend_turn\b", re.IGNORECASE), "本轮结束"),
    (re.compile(r"\bclaim\b", re.IGNORECASE), "领取"),
    (re.compile(r"\bstop\b", re.IGNORECASE), "停下"),
)


def sanitize_user_facing_error(msg: str) -> str:
    """清理面向用户（WebUI / CLI）的报错文案，消除底层工程黑话且避免子串误伤正常词汇。"""
    text = str(msg or "").strip()
    if not text:
        return "发送失败，请稍后重试。"
    from frago.ontology import STARTUP_FAILURE_NOTICES, render_startup_failure_notice

    if text in STARTUP_FAILURE_NOTICES:
        return render_startup_failure_notice(
            text, surface="webui_workbench", kernel_display_name=None
        )
    for pattern, friendly in _USER_ERROR_CANONICAL_PATTERNS:
        if pattern.search(text):
            return friendly
    for pattern, replacement in _USER_ERROR_WORD_REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return text


def _has_borrowed_tmux_target(pooled: Any) -> bool:
    """判断热池会话是否绑定了合法非空的宿主机借住终端目标（排除空串或 Mock 占位对象）。"""
    if pooled is None:
        return False
    target = getattr(pooled, "tmux_target", None)
    return isinstance(target, str) and bool(target.strip())


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _extract_attachment_paths(
    attachments: Sequence[Mapping[str, Any]] | None,
) -> tuple[list[str], list[str]]:
    image_paths: list[str] = []
    doc_paths: list[str] = []
    for item in attachments or ():
        if not isinstance(item, Mapping):
            continue
        path_val = str(item.get("path") or "").strip()
        if not path_val:
            continue
        kind = str(item.get("kind") or item.get("type") or "").strip().lower()
        if kind in {"doc", "file", "document"}:
            doc_paths.append(path_val)
        else:
            image_paths.append(path_val)
    return image_paths, doc_paths


def _can_resume_same_session(session_id: str, family: RecordFamily) -> tuple[bool, str | None]:
    """Guard 4：校验历史记录/认领映射是否已建立，避免首次无历史时假装续接另起新会话。"""
    if family == "coreagent":
        return True, None
    if family == "codex":
        if codex_store.session_meta(session_id) is not None or codex_store.get_binding(session_id) is not None:
            return True, None
        return (
            False,
            "当前会话尚未建立历史记录，无法打断并原地继续；请等待当前轮完成或新建会话。",
        )
    if family == "opencode":
        if opencode_store.session_exists(session_id) or opencode_store.get_binding(session_id) is not None:
            return True, None
        return (
            False,
            "当前会话尚未建立历史记录，无法打断并原地继续；请等待当前轮完成或新建会话。",
        )
    if family == "agy":
        if agy_store.conversation_exists(session_id) or agy_store.get_binding(session_id) is not None:
            return True, None
        return (
            False,
            "当前会话尚未建立历史记录，无法打断并原地继续；请等待当前轮完成或新建会话。",
        )
    # claude-code
    if tc.locate_transcript(session_id) is not None or _coreagent_cwd(session_id) is not None:
        return True, None
    return (
        False,
        "当前会话尚未建立历史记录，无法打断并原地继续；请等待当前轮完成或新建会话。",
    )


def _make_landed_probe(session_id: str, prompt_text: str) -> Callable[[], bool]:
    """构建落地探测闭包：检查最新会话记录里是否已经落入本次注入的 ``user.say``。"""
    from frago.session import record_reader as _rr

    baseline_ids: set[str] = set()
    baseline_count = 0
    with contextlib.suppress(Exception):
        existing = _rr.read_records(session_id, tail=True, limit=40)
        baseline_count = len(existing)
        baseline_ids = {str(getattr(r, "id", "") or "") for r in existing if getattr(r, "id", None)}

    needle = " ".join(prompt_text.strip().split())[:64]

    def _landed() -> bool:
        try:
            recent = _rr.read_records(session_id, tail=True, limit=30)
        except Exception:  # noqa: BLE001
            return False
        if not recent:
            return False
        for idx, rec in enumerate(recent):
            if getattr(rec, "kind", "") != "user.say":
                continue
            rid = str(getattr(rec, "id", "") or "")
            is_new = (rid and rid not in baseline_ids) or (
                not baseline_ids and len(recent) > baseline_count and idx >= max(0, len(recent) - 3)
            )
            if not is_new and baseline_ids:
                continue
            payload = getattr(rec, "payload", None)
            txt = payload.get("text", "") if isinstance(payload, Mapping) else str(payload or "")
            norm = " ".join(str(txt).split())
            if not needle or needle in norm or norm in needle:
                return True
        return False

    return _landed


def _write_interrupt_audit_record(
    *,
    session_id: str,
    source: str,
    preserved_queue_count: int,
    abort_epoch: int,
    kernel: str,
) -> None:
    """在会话历史及边车审计文件中写入可读的打断发送记录。"""
    from frago.server.services import workbench_queue
    from frago.session import coreagent_store

    who = "命令行" if source == "cli" else "网页工作台"
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if preserved_queue_count > 0:
        content = (
            f"已由{who}在 {when} 打断当前任务并原地发送新消息；"
            f"队列中原有 {preserved_queue_count} 条待发任务已完整保留，当前轮完成后会自动继续。"
        )
    else:
        content = f"已由{who}在 {when} 打断当前任务并原地发送新消息。"

    audit_row = {
        "type": "system",
        "subtype": "informational",
        "level": "warning",
        "isMeta": True,
        "content": content,
        "sessionId": session_id,
        "timestamp": when,
        "source": source,
        "preserved_queue_count": preserved_queue_count,
        "abort_epoch": abort_epoch,
        "kernel": kernel,
    }

    with contextlib.suppress(OSError):
        qdir = workbench_queue.queue_dir(session_id)
        qdir.mkdir(parents=True, exist_ok=True)
        with (qdir / "workbench-audit.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(audit_row, ensure_ascii=False) + "\n")

    native_path: Path | None = None
    if kernel == "coreagent":
        native_path = coreagent_store.find_session_file(session_id)
    elif kernel == "claude-code":
        native_path = tc.locate_transcript(session_id)
    if native_path is not None and native_path.is_file():
        with contextlib.suppress(OSError), native_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(audit_row, ensure_ascii=False) + "\n")


def _send_soft_interrupt_keys(
    tmux_target: str,
    pooled: Any | None,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Tier 1 软中断：优先通过池对象或统一 tmux_cmd 发送 Escape / 单次 C-c。

    等待时长按当前 tmux server 的 ``escape-time`` 动态计算（``max(0.25, ms/1000 + 0.1)``，
    读不到默认 ``0.6s``），绝不修改用户全局 tmux 配置且根治 ``Escape`` + ``C-c`` 合并成 ``M-C-c``。
    """
    from frago.agent_driver.pane_lock import pane_write_lock
    from frago.agent_driver.tmux_cmd import build_tmux_argv, soft_interrupt_escape_delay_s

    esc_runner = None
    if pooled is not None and not getattr(pooled, "_native_client", True):
        run_fn = getattr(pooled, "_run", None)
        if callable(run_fn):
            esc_runner = run_fn
    delay_s = soft_interrupt_escape_delay_s(runner=esc_runner)

    with pane_write_lock(tmux_name=tmux_target):
        if pooled is not None and callable(getattr(pooled, "send_keys", None)):
            with contextlib.suppress(Exception):
                pooled.send_keys("Escape")
            sleep_fn(delay_s)
            with contextlib.suppress(Exception):
                pooled.send_keys("C-c")
            return

        with contextlib.suppress(Exception):
            subprocess.run(
                build_tmux_argv("send-keys", "-t", tmux_target, "Escape"),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        sleep_fn(delay_s)
        with contextlib.suppress(Exception):
            subprocess.run(
                build_tmux_argv("send-keys", "-t", tmux_target, "C-c"),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )


def _interrupt_and_reinject_impl(
    *,
    session_id: str,
    prompt_text: str,
    cwd_hint: str | None,
    source: str,
    abort_epoch: int,
    is_borrowed_harness: bool,
    preserved_queue_count: int,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """执行四守卫下的中断与同会话原地续接注入（Tier 1 软中断 → Tier 2 同会话重建）。"""
    from frago.server.services import (
        coreagent_runner,
        tmux_sessions_service,
        ui_session_runner,
        workbench_queue,
    )

    target = resolve_target(session_id, cwd_hint=cwd_hint)
    landed = _make_landed_probe(session_id, prompt_text)

    if target.family == "coreagent":
        who = "命令行用户" if source == "cli" else "页面上的人"
        coreagent_runner.stop(session_id, by=who)
        try:
            wait_deadline = clock_fn() + 3.0
            while clock_fn() < wait_deadline:
                if not coreagent_runner.running(session_id) and not coreagent_runner.has_external_live_session(
                    session_id
                ):
                    break
                sleep_fn(0.1)
            status = send_when_idle(session_id, prompt_text, landed=landed, confirm_s=15.0)
        except Exception as exc:
            with contextlib.suppress(Exception):
                exc.process_disturbed = True  # type: ignore[attr-defined]
            raise
        if status != "landed":
            return {
                "landed": False,
                "process_disturbed": True,
                "tier": "coreagent_stop_reinject",
                "used_tmux_kill_session": False,
                "error": "未能确认新消息送达会话，原排队任务与草稿已完整保留。",
            }
        return {
            "landed": True,
            "tier": "coreagent_stop_reinject",
            "used_tmux_kill_session": False,
            "abort_epoch": abort_epoch,
            "preserved_queue_count": preserved_queue_count,
        }

    runner = ui_session_runner.get_runner()
    pooled = runner._pool.peek(session_id)
    link = tmux_sessions_service.find_for_session(session_id)
    tmux_name = (
        getattr(pooled, "tmux_name", None)
        or (link.name if link is not None else None)
    )
    borrowed = bool(
        is_borrowed_harness
        or _has_borrowed_tmux_target(pooled)
        or (link is not None and not link.name.startswith("frago-agent-"))
    )

    # Tier 1: Soft interrupt on live tmux harness
    if tmux_name:
        _send_soft_interrupt_keys(tmux_name, pooled, sleep_fn=sleep_fn)
        soft_deadline = clock_fn() + 1.5
        while clock_fn() < soft_deadline:
            if not workbench_queue.is_session_busy(session_id):
                status = send_when_idle(session_id, prompt_text, landed=landed, confirm_s=12.0)
                if status == "landed":
                    return {
                        "landed": True,
                        "tier": "soft_interrupt",
                        "used_tmux_kill_session": False,
                        "abort_epoch": abort_epoch,
                        "preserved_queue_count": preserved_queue_count,
                    }
                break
            sleep_fn(0.15)

    # Tier 2: Safe exit / rebuild
    if borrowed:
        borrowed_quit_sent = False
        # Guard 2: NEVER execute tmux kill-session on borrowed terminal!
        if _has_borrowed_tmux_target(pooled):
            with contextlib.suppress(Exception):
                runner.evict(session_id)
        elif tmux_name:
            from frago.agent_driver.drivers import get_driver
            from frago.agent_driver.tmux_session import TmuxAgentSession

            borrowed_sess = TmuxAgentSession(
                session_id=session_id,
                driver=get_driver(target.agent_type),
                cwd=target.cwd or ".",
                tmux_target=tmux_name,
            )
            if borrowed_sess.has_live_agent() is True:
                borrowed_sess._quit_agent_in_target()
                borrowed_quit_sent = True
        try:
            if not workbench_queue.is_session_busy(session_id):
                status = send_when_idle(session_id, prompt_text, landed=landed, confirm_s=12.0)
                if status == "landed":
                    return {
                        "landed": True,
                        "tier": "borrowed_graceful_reinject",
                        "used_tmux_kill_session": False,
                        "abort_epoch": abort_epoch,
                        "preserved_queue_count": preserved_queue_count,
                    }
            raise HarnessReclaimForbiddenError(
                "当前终端为宿主机共享终端，不支持自动强行重启；请等待当前轮结束或在原终端手动停止后再发送。"
            )
        except Exception as exc:
            if borrowed_quit_sent:
                with contextlib.suppress(Exception):
                    exc.process_disturbed = True  # type: ignore[attr-defined]
            raise

    old_pids: tuple[int, ...] = ()
    if tmux_name:
        with contextlib.suppress(Exception):
            old_pids = tuple(tmux_sessions_service._pane_pids().get(tmux_name, ()))

    disturbed = False
    used_kill = False
    try:
        runner.evict(session_id)
        disturbed = True
        if tmux_name:
            close_res = tmux_sessions_service.close_sessions([tmux_name])
            used_kill = any(bool(r.get("ok")) and r.get("via") == "tmux" for r in close_res)

        # Codex single-writer lock safety: wait until old pane PIDs exit before resume
        if target.family == "codex" and old_pids:
            pid_deadline = clock_fn() + 5.0
            while clock_fn() < pid_deadline:
                if not any(_pid_is_alive(p) for p in old_pids):
                    break
                sleep_fn(0.15)

        status = send_when_idle(session_id, prompt_text, landed=landed, confirm_s=25.0)
    except Exception as exc:
        if disturbed:
            with contextlib.suppress(Exception):
                exc.process_disturbed = True  # type: ignore[attr-defined]
        raise

    if status != "landed":
        return {
            "landed": False,
            "process_disturbed": True,
            "tier": "same_session_rebuild",
            "used_tmux_kill_session": used_kill,
            "error": "打断并原地重启后未能确认新消息送达会话，原排队任务与草稿已完整保留。",
        }
    return {
        "landed": True,
        "tier": "same_session_rebuild",
        "used_tmux_kill_session": used_kill,
        "abort_epoch": abort_epoch,
        "preserved_queue_count": preserved_queue_count,
    }


def try_rebuild_drifted_harness(
    session_id: str,
    *,
    cwd_hint: str | None = None,
    is_borrowed_harness: bool = False,
) -> tuple[bool, str]:
    """受控重建已偏离原对话视图的自托管终端承载（PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1 方案 A 收窄版）。

    仅在同时满足以下刚性条件时停杀偏离承载并驱逐池句柄，让下一次投喂重新拉起干净单栏对话：
    1. 非借住承载（严格复用三路合取，且 tmux 名必须以 ``frago-agent-`` 开头，100% 豁免外部/借住终端）；
    2. 具备可验证原生续接能力（``_can_resume_same_session`` 为 True）。
    """
    from frago.server.services import tmux_sessions_service, ui_session_runner

    sid = (session_id or "").strip()
    if not sid:
        return False, "empty_session_id"
    target = resolve_target(sid, cwd_hint=cwd_hint)
    if target.family == "coreagent":
        return False, "coreagent_no_tmux_harness"

    can_resume, no_binding_reason = _can_resume_same_session(sid, target.family)
    if not can_resume:
        return False, no_binding_reason or "no_binding_to_resume"

    runner = ui_session_runner.get_runner()
    pooled = runner._pool.peek(sid)
    link = tmux_sessions_service.find_for_session(sid)
    tmux_name = (
        getattr(pooled, "tmux_name", None)
        or (link.name if link is not None else None)
    )
    borrowed = bool(
        is_borrowed_harness
        or _has_borrowed_tmux_target(pooled)
        or (link is not None and not link.name.startswith("frago-agent-"))
        or (not tmux_name or not str(tmux_name).startswith("frago-agent-"))
    )
    if borrowed:
        return False, "borrowed_terminal_protected"

    runner.evict(sid)
    tmux_sessions_service.close_sessions([str(tmux_name)])
    logger.warning(
        "已受控重建切偏自托管终端承载（session=%s, family=%s, tmux=%s）",
        sid,
        target.family,
        tmux_name,
    )
    return True, "rebuilt"


def build_session_send_runtime_hooks(
    *,
    prompt_override: str | None = None,
    raw_text: str | None = None,
    cwd_hint: str | None = None,
    wait: bool = True,  # noqa: ARG001
    on_submitted: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """构建给 ``SessionOntologyService`` 的五内核统一运行态回调表（Gate 3/4 单源）。"""
    from frago.server.services import (
        tmux_sessions_service,
        ui_session_runner,
        workbench_queue,
    )

    hook_on_submitted = on_submitted

    def _probe_dispatch_state(sid: str) -> dict[str, Any]:
        target = resolve_target(sid, cwd_hint=cwd_hint)
        if target.is_new:
            from frago.server.services import coreagent_runner

            busy = bool(coreagent_runner.busy(sid)) if target.family == "coreagent" else False
            return {
                "is_busy": busy,
                "block_reason": "running" if busy else None,
                "queue_suspended": False,
                "queue_count": 0,
                "kernel": target.family,
                "abort_epoch": 0,
                "cwd": target.cwd,
            }
        q_state = workbench_queue.evaluate_queue_state(sid)
        busy = workbench_queue.is_session_busy(sid)
        queue_count = len(workbench_queue.list_raw_queue(sid))
        queue_suspended = bool(q_state.get("queue_suspended"))
        cross_injecting = bool(q_state.get("injecting"))
        candidate_text = raw_text if raw_text is not None else (prompt_override or "")
        is_card_answer = isinstance(candidate_text, str) and candidate_text.lstrip().startswith("【answer】")
        if queue_suspended:
            block_reason: str | None = q_state.get("block_reason") or "queue_suspended"
        elif cross_injecting:
            block_reason = "inject_locked"
        elif busy:
            block_reason = "running"
        elif queue_count > 0 and q_state.get("blocked_by_card") and not is_card_answer:
            block_reason = "pending_decision_card"
        else:
            block_reason = None
        return {
            "is_busy": bool(busy),
            "block_reason": block_reason,
            "queue_suspended": queue_suspended,
            "queue_count": queue_count,
            "kernel": target.family,
            "abort_epoch": int(q_state.get("abort_epoch") or 0),
            "cwd": target.cwd,
        }

    def _enqueue(
        *,
        session_id: str,
        message: str = "",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        skills: Sequence[str] | None = None,
        employees: Sequence[str] | None = None,  # noqa: ARG001
        source: str = "web",  # noqa: ARG001
        block_reason: str | None = None,
        queue_suspended: bool = False,
    ) -> dict[str, Any]:
        target = resolve_target(session_id, cwd_hint=cwd_hint)
        final_prompt = prompt_override if prompt_override is not None else message
        display_text = raw_text if raw_text is not None else message
        img_paths, doc_paths = _extract_attachment_paths(attachments)
        is_card_answer = isinstance(display_text, str) and display_text.lstrip().startswith("【answer】")
        from frago.ontology.runtime import CIRCUIT_BREAKER_BLOCK_REASONS

        live_ctrl = workbench_queue.get_queue_control_state(session_id)
        effective_block_reason = block_reason or live_ctrl.get("block_reason")
        if (
            is_card_answer
            and queue_suspended
            and effective_block_reason not in CIRCUIT_BREAKER_BLOCK_REASONS
        ):
            workbench_queue.resume_queue(session_id)
            queue_suspended = False
            if block_reason == "queue_suspended":
                block_reason = None
        workbench_queue.enqueue(
            session_id,
            text=display_text,
            prompt=final_prompt,
            skills=list(skills or ()),
            image_paths=img_paths,
            doc_paths=doc_paths,
            cwd=target.cwd or cwd_hint,
            auto_schedule=not queue_suspended,
            prepend=is_card_answer,
        )
        items = workbench_queue.list_queue(session_id)
        ctrl = workbench_queue.get_queue_control_state(session_id)
        return {
            "status": "queued",
            "queue_position": len(items),
            "items": items,
            "queue_rev": int(ctrl.get("queue_rev") or 0),
            "abort_epoch": int(ctrl.get("abort_epoch") or 0),
            "block_reason": block_reason,
            "queue_suspended": queue_suspended,
        }

    def _dispatch(
        *,
        session_id: str,
        message: str = "",
        attachments: Sequence[Mapping[str, Any]] | None = None,  # noqa: ARG001
        skills: Sequence[str] | None = None,  # noqa: ARG001
        employees: Sequence[str] | None = None,  # noqa: ARG001
        source: str = "web",
        agent_kernel_id: str | None = None,  # noqa: ARG001
        origin: str | None = None,
        on_submitted: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        final_prompt = prompt_override if prompt_override is not None else message
        eff_origin = origin or ("web" if source == "web" else "terminal")
        send_kwargs: dict[str, Any] = {
            "cwd_hint": cwd_hint,
            "origin": eff_origin,
        }
        if on_submitted is not None or hook_on_submitted is not None:
            submitted_lock = threading.Lock()
            submitted_fired = False

            def _combined_on_submitted() -> None:
                nonlocal submitted_fired
                with submitted_lock:
                    if submitted_fired:
                        return
                    submitted_fired = True
                if on_submitted is not None:
                    with contextlib.suppress(Exception):
                        on_submitted()
                if hook_on_submitted is not None:
                    with contextlib.suppress(Exception):
                        hook_on_submitted()

            if ui_session_runner._accepts_kw(send, "on_submitted"):
                send_kwargs["on_submitted"] = _combined_on_submitted
        activation = send(
            session_id,
            final_prompt,
            **send_kwargs,
        )
        return {
            "status": activation.status,
            "text": activation.text,
            "session_id": session_id,
            "items": [],
        }

    def _post_dispatch(
        *,
        session_id: str,
        dispatch_result: Mapping[str, Any] | None = None,  # noqa: ARG001
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        with contextlib.suppress(record_reader.UnknownSessionFamily):
            from frago.ontology.runtime import CIRCUIT_BREAKER_BLOCK_REASONS

            ctrl_post = workbench_queue.get_queue_control_state(session_id)
            if (
                ctrl_post.get("queue_suspended")
                and ctrl_post.get("block_reason") not in CIRCUIT_BREAKER_BLOCK_REASONS
            ):
                workbench_queue.resume_queue(session_id)
            items = workbench_queue.list_queue(session_id)
        return {"items": items}

    def _probe_interrupt_state(sid: str) -> dict[str, Any]:
        target = resolve_target(sid, cwd_hint=cwd_hint)
        if target.is_new:
            from frago.server.services import coreagent_runner

            busy = bool(coreagent_runner.busy(sid)) if target.family == "coreagent" else False
            return {
                "is_busy": busy,
                "is_borrowed": False,
                "can_resume": False,
                "no_binding_reason": "当前会话尚未建立历史记录，无法中断后原地续接；请等待当前轮完成或新建会话。",
                "queue_count": 0,
                "kernel": target.family,
                "current_abort_epoch": 0,
            }
        is_busy = workbench_queue.is_session_busy(sid)
        queue_count = len(workbench_queue.list_raw_queue(sid))
        ctrl = workbench_queue.get_queue_control_state(sid)
        runner = ui_session_runner.get_runner()
        pooled = runner._pool.peek(sid)
        link = tmux_sessions_service.find_for_session(sid)
        is_borrowed = bool(
            _has_borrowed_tmux_target(pooled)
            or (link is not None and not link.name.startswith("frago-agent-"))
        )
        can_resume, no_binding_reason = _can_resume_same_session(sid, target.family)
        return {
            "is_busy": bool(is_busy),
            "is_borrowed": is_borrowed,
            "can_resume": can_resume,
            "no_binding_reason": no_binding_reason,
            "queue_count": queue_count,
            "kernel": target.family,
            "current_abort_epoch": int(ctrl.get("abort_epoch") or 0),
        }

    def _interrupt_and_reinject(
        *,
        session_id: str,
        message: str = "",
        attachments: Sequence[Mapping[str, Any]] | None = None,  # noqa: ARG001
        skills: Sequence[str] | None = None,  # noqa: ARG001
        employees: Sequence[str] | None = None,  # noqa: ARG001
        source: str = "web",
        abort_epoch: int = 1,
        is_borrowed_harness: bool = False,
        preserved_queue_count: int = 0,
    ) -> dict[str, Any]:
        final_prompt = prompt_override if prompt_override is not None else message
        workbench_queue.mark_interrupt_in_progress(session_id, True)
        try:
            return _interrupt_and_reinject_impl(
                session_id=session_id,
                prompt_text=final_prompt,
                cwd_hint=cwd_hint,
                source=source,
                abort_epoch=abort_epoch,
                is_borrowed_harness=is_borrowed_harness,
                preserved_queue_count=preserved_queue_count,
            )
        finally:
            workbench_queue.mark_interrupt_in_progress(session_id, False)

    def _write_audit_record(
        *,
        session_id: str,
        source: str,
        preserved_queue_count: int,
        abort_epoch: int,
        kernel: str,
    ) -> None:
        _write_interrupt_audit_record(
            session_id=session_id,
            source=source,
            preserved_queue_count=preserved_queue_count,
            abort_epoch=abort_epoch,
            kernel=kernel,
        )

    return {
        "session_lock": workbench_queue.session_inject_lock,
        "queue_lock": workbench_queue._lock_for,
        "inject_guard": workbench_queue.cross_process_inject_guard,
        "probe_dispatch_state": _probe_dispatch_state,
        "enqueue": _enqueue,
        "dispatch": _dispatch,
        "dispatch_idle": _dispatch,
        "post_dispatch": _post_dispatch,
        "probe_interrupt_state": _probe_interrupt_state,
        "suspend_queue": workbench_queue.suspend_queue,
        "resume_queue": workbench_queue.resume_queue,
        "interrupt_and_reinject": _interrupt_and_reinject,
        "write_audit_record": _write_audit_record,
    }
