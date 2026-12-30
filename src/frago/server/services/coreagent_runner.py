"""把页面上打的一句话交给 CoreAgent，在那一场会话上接着跑。

## 为什么这一家不走另外三家那条路

工作台里的 Claude Code、codex、opencode 都是**交互式命令行程序**：起一个 tmux、把它挂在
那儿，之后每句话 send-keys 进去，上下文一直在它自己的进程里。CoreAgent 不是那样的东西，
它是 frago 自己的 agent 循环——交一件事、跑、给答案。

## 但它有自己的「挂着的 stdin」

内核认 ``--input-format stream-json``：一个进程、一根 stdin，一行一条用户消息，每跑完一轮
交一行 ``result``，第 2 轮起把上下文留在内存里接着说（见 frago-core 的 ``kernel/mod.rs``
那个 ``while`` 循环）。这与 tmux 里那根 stdin 是同一件事的两个外观——区别只在 CoreAgent
没有一块屏。

2026-10-02 实测两条消息喂进一个进程：第 1 轮 ``input_tokens: 7058``，第 2 轮
``input_tokens: 366 / cache_read: 5120``。上下文确实没重放。

所以这一家从「一轮一进程」改成**常驻进程 + 按会话排队**：来了话就入队，喂料线程顺序往
stdin 写，不再当场拒掉第二句。

## 一场会话同一时刻只许一个进程

两个进程对着同一个编号跑，会往同一份记录里交替写行：记录读回来是两轮串在一起的胡话，
而页面上看不出任何异样。常驻之后这条更容易违反——进程活着，更要拦住第二个。所以
:data:`_sessions` 里一场只有一条 :class:`_Session`，它自带锁。

## 不等它跑完

一轮可能跑几分钟。页面要的不是这一轮的返回值——记录流那条路本来就在盯着那份 jsonl，
一行写下去页面就看得见。所以等一个不长的时限，到点还没完就先回「在跑」，队列照常在跑。

分层：服务层。可以 import ``session/``，NEVER import ``cli/``。
"""

from __future__ import annotations

import atexit as _atexit_mod
import contextlib
import json
import logging
import queue
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from frago.server.services.ui_session_runner import SessionActivation

logger = logging.getLogger(__name__)

#: 一轮的墙钟上限，交给内核自己收场（它超时会把这件事写进会话记录）。
#: 给得比一次问答宽得多：CoreAgent 在页面上接的多半是「帮我把这件事办完」。
TURN_TIMEOUT_S = 1800.0

#: 等一轮答完最多等多久再先回「在跑」。与另外三家那条路的一轮等待量级一致。
WAIT_S = 180.0

#: 看护线程按这个间隔看一眼：卡住的那一轮该放开了没有、闲够了的进程该收掉了没有。
#: 投喂那条路不等整轮、也不按点轮着看——有话才动，这类按时的活归这里。
_JANITOR_INTERVAL_S = 1.0

#: 叫醒喂料线程的哨子。它平时阻塞在队列上等下一句话；叫停/停机时塞一个进去，让它当场
#: 看见 ``closed`` 退出去，而不是一直挂到进程结束。
_WAKE = object()

#: 闲着多久就把进程收掉（秒）。保它的全部价值是省掉下一轮的历史重放；一轮重放几秒到
#: 几十秒，而闲置进程占的是内存。20 分钟是「问完一句、去别处转一圈回来接着问」的典型
#: 间隔，与 PA 那套的活跃窗口（15 分钟）同一量级、略宽。
IDLE_EVICT_S = 1200.0

#: 一场会话最多排多少句。超了当场拒，**不丢最旧的**——丢最旧等于静默吃掉人已经打出去的
#: 话，而人以为发出去了，这跟本模块要解决的问题是同一类伤害。
QUEUE_MAX = 32

#: 关掉 stdin 之后等内核自己收场的时间。实测它读到 EOF 就干净退出（exit_code 0），
#: 通常远快于此；这个是兜底，超了就补一刀。
_REAP_GRACE_S = 10.0

#: 人按下叫停之后，等内核自己把手上这一轮收掉的时间。比 :data:`_REAP_GRACE_S` 短得多：
#: 空闲回收是在没人等的时候慢慢等，叫停是人等不下去了才按的。
_STOP_GRACE_S = 5.0

#: 关 stdin 等不到、送了 SIGTERM 之后，再等这么久。还不动才补 SIGKILL。
#:
#: 这两级不是走过场：SIGKILL 之下内核没有任何收尾的机会，它正跑着的那条命令会被 init
#: 收养、接着跑（本机实测：叫停两次，留下两对还在睡的进程），而人按下停止的意思正是
#: 「别再动了」。先给一个能被捕到的信号，那一边就有机会把手上的活收掉。
_TERM_GRACE_S = 3.0


class CoreAgentBusy(RuntimeError):
    """这一场现在收不下这句话：队列排满了。

    单立一档：让它落进通用的 500，页面上只剩一句「没发出去」，人会以为出了故障，而实际
    只需要等它答完。**排队本身不再抛这个**——改前它是「这一场在跑」的常态回应，现在只有
    排满才抛。
    """


class CoreAgentUnavailable(RuntimeError):
    """内核不在，或者它一上来就起不来（多半是没给 CoreAgent 配连接）。"""


@dataclass
class _Session:
    """一场会话的常驻进程与待办队列。

    状态只有四种：``absent``（没进程）、``starting``（进程起了、还没跑完第一轮）、
    ``idle``（跑完了，等下一行）、``busy``（当前轮在跑）。``lock`` 串起所有状态迁移——
    本模块被多个页面线程、一个喂料线程、一个读线程同时碰。
    """

    session_id: str
    cwd: str
    title: str | None = None
    profile_id: str | None = None
    state: str = "absent"
    proc: subprocess.Popen | None = None
    pending: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=QUEUE_MAX))
    #: 最近一轮的结论，供 ``send`` 在等到的情形下直接交出。
    last_result: dict[str, object] = field(default_factory=dict)
    #: 最近一次有动静的时刻（入队、投喂、收到 stdout 进展或 result、状态切换），供外部观测与活跃锚点读取。
    touched_at: float = field(default_factory=time.time)
    #: 当前忙碌轮次最近一次真实进展的时刻（入队/投喂/收到 stdout 事件时刷新），静默超时据此判定。
    last_progress_at: float = field(default_factory=time.time)
    #: 进入 ``idle`` 状态的独立起始时刻，与 ``touched_at`` / ``last_progress_at`` 解耦，空闲回收据此判定。
    idle_since: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    feeder: threading.Thread | None = None
    reader: threading.Thread | None = None
    #: 按点看一眼的那条：卡住的一轮放开、闲够了的进程回收。与投喂分开，投喂只「有话才动」。
    janitor: threading.Thread | None = None
    #: 这一轮的交卷信号：喂料线程写出一行后清掉，读线程收到 result 后置上。
    turn_done: threading.Event = field(default_factory=threading.Event)
    #: 自上一次交卷以来写进 stdin 的条数。喂料线程不再等整轮，写出去的话可能还在内核
    #: 手里没被读到；叫停时要把它们一并算作作废，不然「人刚发的话不见了」在返回值里
    #: 一个数都没有。每收到一条 result 归零，所以不会越攒越多。
    in_flight: int = 0
    #: 单调递增轮次序号与在途轮次 FIFO，拦截旧轮次迟到的 result/timeout 误重置新轮次。
    turn_seq: int = 0
    in_flight_turns: list[int] = field(default_factory=list)
    pending_turns: list[int] = field(default_factory=list)
    #: runner 轮次序号 → 本体存储 turn_seq 映射，供收口时带单调栅栏校验，防 Turn 1 迟到覆盖 Turn 2。
    onto_turn_seqs: dict[int, int] = field(default_factory=dict)
    #: 这一场被叫停了（或服务要停了）。置上之后喂料线程不再往下走，自己退出去。
    closed: bool = False
    #: 虚拟桌面导演等无人值守会话：人看的是桌面画面而不是工作台聊天页，关闭轻量审阅与拍板卡强拦。
    unattended: bool = False
    #: 虚拟桌面专职主操作员会话：仅允许调用 agent_os 提供的操作工具（Bash(frago desktop:*)）。
    desktop_operator: bool = False
    #: 交互载体（如 "webui"）：仅 WebUI 发起/续接的会话设为 "webui"，注入 FRAGO_SURFACE=webui。
    surface: str | None = None
    #: 模型或角色绑定已切换：若当前正忙，在本轮交卷回到 idle 时立即回收旧进程，让下一轮按新模型重起。
    reload_on_idle: bool = False
    #: 额外注入子进程的环境变量（如 FRAGO_CONV_KEY / FRAGO_EMPLOYEE_ID / FRAGO_AGENT_ROLE / profile env）。
    extra_env: dict[str, str] = field(default_factory=dict)


_sessions: dict[str, _Session] = {}
_sessions_lock = threading.Lock()

_DIRECTOR_SKILL_MARKER = 'name="how-frago-agent-runs-an-agent-os"'
_DESKTOP_OPERATOR_TAG_MARKER = '<frago-employee id="desktop-operator"'
_DESKTOP_OPERATOR_ALLOWED_TOOLS: tuple[str, ...] = ("Bash(frago desktop:*)",)
_DESKTOP_OPERATOR_DISALLOWED_TOOLS: tuple[str, ...] = ()


def _is_director_prompt(prompt: str) -> bool:
    return _DIRECTOR_SKILL_MARKER in prompt


def _is_desktop_operator_session(session_id: str, prompt: str) -> bool:
    if _DESKTOP_OPERATOR_TAG_MARKER in prompt:
        return True
    with contextlib.suppress(Exception):
        from frago.server.services import stage_orchestrator

        if stage_orchestrator.is_desktop_operator_session(session_id):
            return True
    with contextlib.suppress(Exception):
        from frago.employee.store import get_post

        post = get_post("desktop-operator")
        if post and session_id in (post.active_session_ids or []):
            return True
    return False


def _session_for(
    session_id: str,
    cwd: str,
    title: str | None,
    *,
    profile_id: str | None = None,
    unattended: bool = False,
    desktop_operator: bool = False,
    surface: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> _Session:
    """取这一场的常驻条目，没有就建一个（此时还没起进程）。"""
    clean_surface = surface.strip() if isinstance(surface, str) and surface.strip() else None
    clean_env = {str(k): str(v) for k, v in (extra_env or {}).items() if v is not None}
    with _sessions_lock:
        got = _sessions.get(session_id)
        if got is None:
            got = _Session(
                session_id=session_id,
                cwd=cwd,
                title=title,
                profile_id=profile_id,
                unattended=unattended or desktop_operator,
                desktop_operator=desktop_operator,
                surface=clean_surface,
                extra_env=clean_env,
            )
            _sessions[session_id] = got
        else:
            got.cwd = cwd
            if title:
                got.title = title
            if profile_id is not None:
                got.profile_id = profile_id or None
            if unattended or desktop_operator:
                got.unattended = True
            if desktop_operator:
                got.desktop_operator = True
            if clean_surface:
                got.surface = clean_surface
            if extra_env is not None:
                got.extra_env = clean_env
        return got


def _resolve_coreagent_origin(sess: _Session, onto_svc: Any) -> str:
    """解析 CoreAgent 会话来源，严禁把已有 worker/schedule/terminal 出身覆写为 web。"""
    with contextlib.suppress(Exception):
        existing = onto_svc.get_session(sess.session_id)
        if existing is not None:
            if getattr(existing, "is_worker", False) is True:
                return "worker"
            ex_origin = getattr(existing, "origin", None)
            if isinstance(ex_origin, str) and ex_origin.strip():
                return ex_origin.strip()
    env_origin = str(sess.extra_env.get("FRAGO_SESSION_ORIGIN") or "").strip()
    if env_origin:
        return env_origin
    if str(sess.extra_env.get("FRAGO_AGENT_ROLE") or "").strip().lower() == "worker":
        return "worker"
    if (
        str(sess.extra_env.get("FRAGO_SCHEDULE_ID") or "").strip()
        or str(sess.extra_env.get("FRAGO_UNATTENDED") or "").strip() == "1"
    ):
        return "schedule"
    with contextlib.suppress(Exception):
        from frago.session.session_origin import load_origin_index

        obs = load_origin_index().origin_of(sess.session_id)
        if obs in {"worker", "schedule"}:
            return obs
    return "web"


def _coreagent_has_unanswered_card(session_id: str) -> bool:
    with contextlib.suppress(Exception):
        from frago.server.services import workbench_queue
        from frago.session import record_reader

        recs = record_reader.read_records(session_id)
        if recs:
            return workbench_queue.has_interactive_card_in_tail_turns(recs)
    return False


def running(session_id: str) -> bool:
    """这一场现在有没有活进程（含正在起、正在跑）。

    语义与改前一致：改前是「这一场有进程在跑」，现在是「这一场有常驻进程」。``busy``
    不再等于「发不进去」——那是 :func:`queued_count` 与队列上限管的事。
    """
    with _sessions_lock:
        got = _sessions.get(session_id)
    return got is not None and got.state != "absent"


def has_external_live_session(session_id: str) -> bool:
    """当前进程并未托管 ``session_id``，但本机已有另一进程（如 ``frago server``）持有其活 tmux 面板。"""
    if running(session_id):
        return False
    if not _should_use_tmux():
        return False
    from frago.agent_driver.coreagent_pane_host import has_live_tmux_session

    return has_live_tmux_session(session_id)


def live_cwd(session_id: str) -> str | None:
    """此刻还开着的这一场跑在哪个目录；没有常驻条目或已收掉时返回 None。"""
    with _sessions_lock:
        got = _sessions.get(session_id)
    if got is None or got.state == "absent":
        return None
    return got.cwd or None


def last_touched_at(session_id: str) -> float | None:
    """此刻还开着的这一场最近一次活动时间戳；无活跃条目时返回 None。"""
    with _sessions_lock:
        got = _sessions.get(session_id)
        if got is None or got.state == "absent":
            return None
        return got.touched_at


def live_states() -> dict[str, bool]:
    """此刻还开着的每一场 → 它是不是正在跑某一轮。

    「有没有常驻进程」与「忙不忙」是两回事：跑完了等下一句话的那些也还开着，但它们是
    闲着，不是在干活。看护那条路要分清楚——一场等人打字的会话静上半个钟头是正常的，
    一场正在跑却半个钟头没有新记录的才是卡住了。

    一次给全而不是逐场问：看护一趟要过上百张卡片，逐场问就要逐场拿一次锁。
    """
    with _sessions_lock:
        return {
            sid: sess.state == "busy"
            for sid, sess in _sessions.items()
            if sess.state != "absent"
        }


def busy(session_id: str) -> bool:
    """这一场此刻是不是正在跑某一轮。

    与「有没有常驻进程」是两回事：跑完了等下一句话的那些也还开着，但它们在等人，
    不是在干活。
    """
    return live_states().get(session_id, False)


@dataclass
class LiveSessionSnapshot:
    """一场还开着的 CoreAgent 会话，给浮窗清点用。

    与 :func:`live_states` 的区别只在粒度：那条路只要「忙不忙」，一次问全是为看护
    上百张卡片；这条路要进程号、工作目录、最近动静，只有人打开浮窗时才问。
    """

    session_id: str
    state: str  # starting / idle / busy
    pid: int | None
    cwd: str
    title: str | None
    #: 最近一次有动静的时刻：发进一句话，或收到一轮 result。
    touched_at: float
    #: 若跑在 tmux 窗格里，对应它的 tmux 会话名（``frago-agent-core_<hex>``）；直跑回退时为 None。
    tmux_name: str | None = None


def live_snapshot() -> list[LiveSessionSnapshot]:
    """此刻还开着进程的每一场 CoreAgent 会话。

    **只读内存登记处，不碰任何记录文件。** 浮窗每打开一次问一趟；读记录是另一条
    缓存好的路（见 ``agent_sessions_service``）。进程号拿不到时给 None——界面据此
    不报内存，而不是编一个 0。
    """
    now = time.time()
    with _sessions_lock:
        out: list[LiveSessionSnapshot] = []
        for sid, sess in _sessions.items():
            if sess.state == "absent":
                continue
            if sess.proc is not None:
                poll_fn = getattr(sess.proc, "poll", None)
                if callable(poll_fn) and poll_fn() is not None:
                    continue
            elif sess.state != "starting":
                continue
            if (
                sess.state == "starting"
                and sess.in_flight == 0
                and sess.touched_at > 0
                and (now - sess.touched_at) > 60.0
            ):
                continue
            out.append(
                LiveSessionSnapshot(
                    session_id=sid,
                    state=sess.state,
                    pid=sess.proc.pid if sess.proc is not None else None,
                    cwd=sess.cwd,
                    title=sess.title,
                    touched_at=sess.touched_at,
                    tmux_name=getattr(sess.proc, "tmux_name", None)
                    if sess.proc is not None
                    else None,
                )
            )
        return out


def queued_count(session_id: str) -> int:
    """这一场还排着几句话说出去。"""
    with _sessions_lock:
        got = _sessions.get(session_id)
    return 0 if got is None else got.pending.qsize()


def new_session_id() -> str:
    """现发一个 CoreAgent 会话编号。

    ``core_`` 前缀是会话页认出"这一场属于 CoreAgent"的唯一判据（内核那边生成编号时
    写的也是它）。发起方自己发编号，才能在会话跑起来之前就把它归好组、记进执行记录。
    """
    return f"core_{uuid.uuid4().hex}"


def start_local_ops(title: str) -> str:
    """给 frago 自己要起的一场 CoreAgent 会话备好编号，并归到「本机管理」那一组。

    定时任务、待办拟稿、外部命令审计都从这里拿编号。两件事在这里一起做完，是因为它们
    在别处一起漏掉过：编号不自己发，这一场就只能叫开口第一句——那是一整段说明书，二十
    场长得一模一样；不归组，它们就堆在左栏未分组区，把人自己那几场埋掉。

    归组失败只记一句日志：归类不成是左栏难看，而让一次定时任务因此不跑是另一个量级的事。

    **名字要调用方自己交给内核**（拼命令时带上 ``--title``）：这几处各自拼自己那条命令，
    这里拿到名字只为写进日志，好在日志里对上号。走 :func:`send` 的那条路把名字直接交给它。
    """
    session_id = new_session_id()
    try:
        from frago.server.services import workbench_groups

        workbench_groups.file_under(
            session_id,
            workbench_groups.LOCAL_OPS_TAG,
            key=workbench_groups.LOCAL_OPS_KEY,
        )
    except Exception:  # noqa: BLE001 — 归组不成不该把任务本身拦下
        logger.warning("把 %s 归到「本机管理」组时出错", session_id, exc_info=True)
    logger.info("coreagent local-ops session %s（%s）", session_id, title)
    return session_id


def binary() -> Path:
    """内核二进制在哪。跟 hook 引擎是同一个文件，不带 ``--engine`` 就是内核。"""
    from frago.init.hook_binary import get_binary_name, get_hook_deploy_dir

    path = get_hook_deploy_dir() / get_binary_name()
    if not path.exists():
        raise CoreAgentUnavailable(
            "frago 的内核还没装好（~/.frago/bin 下找不到），跑一次 frago init 补上"
        )
    return path


def build_command(
    session_id: str,
    *,
    cwd: str,
    title: str | None = None,
    profile_id: str | None = None,
    desktop_operator: bool = False,
) -> list[str]:
    """起这一场的常驻进程时交给内核的那条命令。

    ``--input-format stream-json`` 是常驻的全部：任务从 stdin 一行一条来，一个进程跑很多
    轮，第 2 轮起读回记忆。**不传 ``--prompt``**（那是一次一进程的写法）；内核那边
    ``--input-format stream-json`` 强制要配 ``--output-format stream-json``，所以两个都在。

    ``--session-id`` 是续接：编号指向的记录已经存在时，内核先把那一场读回来；记录不存在
    时它新建这一场。所以「刚建的会话」与「进程被回收后重来」共用这一条路径，不必先探记录
    在不在。

    普通会话工具不加限制；``desktop_operator=True`` 时通过 ``--allowed-tools`` 严格限定
    只允许调用 ``agent_os`` 操作工具（``Bash(frago desktop:*)``），不再封禁 ``frago desktop say``，
    使主操作员在录制视频或执行演示剧本时可主动发出显式解说旁白（``narration``）。
    """
    cmd = [
        str(binary()),
        "--mode", "agent",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--session-id", session_id,
        "--cwd", cwd,
    ]
    if profile_id and profile_id.strip():
        cmd += ["--as-profile", profile_id.strip()]
    if title:
        cmd += ["--title", title]
    if desktop_operator:
        for allowed in _DESKTOP_OPERATOR_ALLOWED_TOOLS:
            cmd += ["--allowed-tools", allowed]
        for disallowed in _DESKTOP_OPERATOR_DISALLOWED_TOOLS:
            cmd += ["--disallowed-tools", disallowed]
    return cmd


def _user_line(prompt: str) -> str:
    """一行用户消息，照 Claude Code 的 ``stream-json`` 形状。"""
    return json.dumps(
        {"type": "user", "message": {"role": "user", "content": prompt}},
        ensure_ascii=False,
    )


_REAL_POPEN = subprocess.Popen


def _should_use_tmux() -> bool:
    """是否通过 tmux 承载常驻 CoreAgent 进程。

    两条不走 tmux 的情况：
    1. 单测把 ``subprocess.Popen`` 换成了替身（``no_real_popen``），此时走替身；
    2. 本机未安装 ``tmux`` 或显式设了 ``FRAGO_COREAGENT_NO_TMUX=1``，自动回退直跑。
    """
    if subprocess.Popen is not _REAL_POPEN:
        return False
    from frago.agent_driver.coreagent_pane_host import tmux_available

    return tmux_available()


def _spawn(sess: _Session) -> None:
    """起这一场的常驻进程并挂上两个线程。调用方持有 ``sess.lock``。"""
    from frago.server.services.subprocess_utils import get_utf8_env

    if sess.desktop_operator:
        cmd = build_command(
            sess.session_id,
            cwd=sess.cwd,
            title=sess.title,
            profile_id=sess.profile_id,
            desktop_operator=True,
        )
    else:
        cmd = build_command(
            sess.session_id,
            cwd=sess.cwd,
            title=sess.title,
            profile_id=sess.profile_id,
        )
    env = get_utf8_env()
    if sess.extra_env:
        env.update(sess.extra_env)
    env["FRAGO_SESSION_ID"] = sess.session_id
    if sess.surface:
        env["FRAGO_SURFACE"] = sess.surface
    if sess.unattended:
        env["FRAGO_REVIEW"] = "off"
        env["FRAGO_STOP_CHECK"] = "off"
    proc = None
    if _should_use_tmux():
        from frago.agent_driver.coreagent_pane_host import TmuxCoreProcess

        try:
            proc = TmuxCoreProcess(
                session_id=sess.session_id,
                cmd=cmd,
                cwd=sess.cwd,
                env=env,
                mode="resident",
            )
        except Exception:  # noqa: BLE001 — tmux 拉起失败时自动回退直跑，不阻断会话创建
            logger.warning(
                "通过 tmux 启动 CoreAgent 失败，回退直接子进程（session=%s）",
                sess.session_id,
                exc_info=True,
            )
            proc = None
    if proc is None:
        proc = subprocess.Popen(  # noqa: S603 — 命令由本模块拼，无 shell
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # 内核的进度话走 stderr，这里不读、别把管道塞满
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=sess.cwd,
            env=env,
            bufsize=1,  # 行缓冲：一轮的 result 立刻读得到，不等它攒满
        )
    now = time.time()
    sess.proc = proc
    sess.state = "starting"
    sess.touched_at = now
    sess.last_progress_at = now
    sess.idle_since = None
    sess.turn_done.clear()
    sess.reader = threading.Thread(
        target=_read_loop, args=(sess,), name=f"coreagent-read-{sess.session_id[:16]}", daemon=True
    )
    sess.feeder = threading.Thread(
        target=_feed_loop, args=(sess,), name=f"coreagent-feed-{sess.session_id[:16]}", daemon=True
    )
    sess.janitor = threading.Thread(
        target=_janitor_loop, args=(sess,), name=f"coreagent-jan-{sess.session_id[:16]}", daemon=True
    )
    sess.reader.start()
    sess.feeder.start()
    sess.janitor.start()
    logger.info(
        "coreagent 常驻进程起来了（session=%s pid=%s tmux=%s）",
        sess.session_id,
        sess.proc.pid,
        getattr(sess.proc, "tmux_name", None),
    )


def _reclaim(sess: _Session) -> None:
    """收掉这一场的进程。调用方持有 ``sess.lock``。

    回收动作就是**关 stdin**：实测内核读到 EOF 自己收场退出（``next_stream_message``
    返回 ``None`` → 循环结束），干净退出，不需要信号。等一小会儿退不掉才动硬的。
    """
    if sess.unattended:
        with contextlib.suppress(Exception):
            from frago.server.services import stage_orchestrator

            stage_orchestrator.cleanup_presenter(sess.session_id)
    proc = sess.proc
    sess.proc = None
    sess.state = "absent"
    sess.idle_since = None
    if proc is None:
        return
    _let_it_go(proc, _REAP_GRACE_S, "空闲回收")


def _let_it_go(proc: subprocess.Popen, grace: float, what: str) -> None:
    """关 stdin → 等 ``grace`` → SIGTERM → 等一小会儿 → SIGKILL。

    关 stdin 这一下同时是「礼」和「实活」：内核读到 EOF 会先把手上的活收掉——正在跑的那条
    命令连进程组一起终止（见 frago-core 的 ``tools::kill_live_groups``），然后这一轮结束、
    进程干净退出。这条路走通了就一步也用不着信号。

    走不通才动硬的，且**先 SIGTERM 后 SIGKILL**：SIGKILL 捕不住，内核来不及收它拉起的命令，
    那些命令会被 init 收养、接着跑。收不干净只记一句日志，NEVER 把它带的这件事本身带崩。
    """
    try:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:  # noqa: BLE001 — 关不成 stdin 也还有下面两级
            logger.warning("%s：关 coreagent 的 stdin 时出错（pid=%s）", what, proc.pid, exc_info=True)
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            logger.info("%s：关 stdin 后 %ss 没退，先送 SIGTERM（pid=%s）", what, grace, proc.pid)
        except Exception:  # noqa: BLE001
            logger.warning("%s：等 coreagent 退出时出错（pid=%s）", what, proc.pid, exc_info=True)
            return
        try:
            proc.terminate()
            proc.wait(timeout=_TERM_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            logger.warning("%s：SIGTERM 之后 %ss 还没退，补一刀（pid=%s）", what, _TERM_GRACE_S, proc.pid)
        except Exception:  # noqa: BLE001
            logger.warning("%s：送 SIGTERM 时出错（pid=%s）", what, proc.pid, exc_info=True)
            return
        try:
            proc.kill()
            proc.wait(timeout=_REAP_GRACE_S)
        except Exception:  # noqa: BLE001
            logger.warning("%s：补刀之后还是收不干净（pid=%s）", what, proc.pid, exc_info=True)
    finally:
        is_sup = getattr(proc, "is_superseded", None)
        superseded = bool(callable(is_sup) and is_sup())
        if not superseded:
            kill_tmux = getattr(proc, "_kill_tmux_quietly", None)
            if callable(kill_tmux):
                with contextlib.suppress(Exception):
                    kill_tmux()
        cleanup = getattr(proc, "cleanup_runtime_dir", None)
        if callable(cleanup):
            with contextlib.suppress(Exception):
                cleanup()


def _proc_has_exited(proc: subprocess.Popen | None) -> bool:
    """安全探测底层进程是否已退出（兼容缺少 ``poll()`` 的 ``TmuxCoreProcess`` 与测试替身）。"""
    if proc is None:
        return True
    poll_fn = getattr(proc, "poll", None)
    if callable(poll_fn):
        return poll_fn() is not None
    return False


def _reconcile_ontology_on_interrupt(
    sess: _Session,
    *,
    reason: str,
    is_alive: bool,
    onto_turn_seq: int | None = None,
) -> None:
    """在锁外将仍滞留于 ``running`` / ``queued`` 的本体会话状态收口为可追溯的 ``error``。"""
    with contextlib.suppress(Exception):
        from frago.session.service import can_write_ontology_store, get_default_session_service

        onto_svc = get_default_session_service()
        if not can_write_ontology_store(onto_svc):
            return
        rec = onto_svc.get_session(sess.session_id)
        if rec is None or rec.lifecycle_state not in ("running", "queued"):
            return
        onto_svc.reconcile_session_lifecycle(
            sess.session_id,
            agent_kernel_id="coreagent",
            origin=_resolve_coreagent_origin(sess, onto_svc),
            is_alive=is_alive,
            observed_error=reason,
            turn_seq=onto_turn_seq,
        )


def _note_turn_timeout(session_id: str, cwd: str, silent_s: float) -> None:
    """往会话记录里补一行：本轮因连续无进展而触发静默超时。"""
    from frago.session import coreagent_store

    try:
        path = coreagent_store.find_session_file(session_id)
        if path is None:
            return
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        mins = max(1, int(round(silent_s / 60.0)))
        row = {
            "type": "system",
            "subtype": "informational",
            "level": "warning",
            "isMeta": True,
            "content": (
                f"本轮已连续约 {mins} 分钟无任何进展输出，调度器在 {when} 按静默超时释放忙碌锁"
                "（未立即强杀进程，你可查看进展、发送后续指令或手动结束运行）。"
            ),
            "sessionId": session_id,
            "cwd": cwd,
            "timestamp": when,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("往会话记录里写「静默超时」提示行失败（session=%s）", session_id, exc_info=True)


def _read_loop(sess: _Session) -> None:
    """读常驻进程的 stdout：逐行判，每读到一条 ``result`` 就是一轮结论到了。"""
    from frago.server.services.coreagent_output import (
        is_interjection_line,
        is_progress_line,
        result_from_line,
    )

    proc = sess.proc
    if proc is None or proc.stdout is None:
        return
    try:
        for line in proc.stdout:
            found = result_from_line(line)
            if found is None:
                if is_interjection_line(line):
                    with sess.lock:
                        # 中途插话被内核并入当前轮次：消费 1 条已投喂计数，但当前轮次仍在跑，至少保留 1
                        if sess.in_flight > 1:
                            sess.in_flight -= 1
                        now = time.time()
                        sess.touched_at = now
                        sess.last_progress_at = now
                        if sess.state == "idle":
                            sess.idle_since = now
                elif is_progress_line(line):
                    with sess.lock:
                        # 内核持续输出工具调用/结果/思考等进展行：刷新活跃与进展锚点，防止长程活跃任务被误判超时
                        now = time.time()
                        sess.touched_at = now
                        sess.last_progress_at = now
                        if sess.state == "starting":
                            sess.state = (
                                "busy" if (sess.in_flight > 0 or sess.pending.qsize() > 0) else "idle"
                            )
                            if sess.state == "idle":
                                sess.idle_since = now
                        elif sess.state == "idle":
                            # 若此前因静默超时释放到 idle 后进程又恢复输出，顺延 idle_since 避免中途被误回收
                            sess.idle_since = now
                continue
            with sess.lock:
                completed_seq = (
                    sess.in_flight_turns.pop(0) if sess.in_flight_turns else sess.turn_seq
                )
                sess.in_flight = max(0, sess.in_flight - 1)
                if completed_seq < sess.turn_seq:
                    logger.warning(
                        "coreagent 忽略旧轮次迟到 result（session=%s completed_seq=%s current_seq=%s）",
                        sess.session_id,
                        completed_seq,
                        sess.turn_seq,
                    )
                    continue
                sess.last_result.clear()
                sess.last_result.update(found)
                if found.get("is_error") or str(found.get("status") or "").lower() == "error":
                    err_snippet = str(found.get("error") or found.get("text") or "")[:300]
                    if err_snippet:
                        with contextlib.suppress(Exception):
                            from frago.ranking.store import observe_runtime_quota_text

                            observe_runtime_quota_text(
                                "coreagent",
                                err_snippet,
                                model_group=str(sess.profile_id or "default"),
                                source="coreagent_runner",
                            )
                now = time.time()
                sess.touched_at = now
                sess.last_progress_at = now
                still_running = sess.in_flight > 0 or sess.pending.qsize() > 0
                if still_running:
                    # 管道或队列里还有后续已投喂/排队轮次：保持 busy，防止协调器误判 idle 强杀
                    sess.state = "busy"
                    sess.idle_since = None
                elif sess.reload_on_idle:
                    sess.reload_on_idle = False
                    _reclaim(sess)
                elif sess.state in ("busy", "starting"):
                    sess.state = "idle"
                    sess.idle_since = now
            if not still_running:
                with contextlib.suppress(Exception):
                    import os

                    from frago.session.service import get_default_session_service
                    from frago.session.store import DEFAULT_SESSION_STORE_PATH

                    onto_svc = get_default_session_service()
                    if (
                        onto_svc.store.store_path != DEFAULT_SESSION_STORE_PATH
                        or not os.environ.get("PYTEST_CURRENT_TEST")
                    ):
                        with sess.lock:
                            can_close_onto = (
                                sess.turn_seq == completed_seq
                                and sess.state != "busy"
                                and sess.in_flight == 0
                                and sess.pending.qsize() == 0
                            )
                            onto_turn_seq = (
                                sess.onto_turn_seqs.pop(completed_seq, None)
                                if can_close_onto
                                else None
                            )
                        if can_close_onto:
                            from frago.session.service import is_background_session

                            resolved_origin = _resolve_coreagent_origin(sess, onto_svc)
                            if found.get("is_error") or found.get("error"):
                                onto_svc.reconcile_session_lifecycle(
                                    sess.session_id,
                                    agent_kernel_id="coreagent",
                                    origin=resolved_origin,
                                    is_alive=False,
                                    observed_error=str(found.get("error") or "session_error"),
                                    turn_seq=onto_turn_seq,
                                )
                            else:
                                cur_rec = onto_svc.ensure_managed_session(
                                    sess.session_id,
                                    agent_kernel_id="coreagent",
                                    origin=resolved_origin,
                                )
                                if getattr(cur_rec, "lifecycle_state", None) == "running":
                                    is_bg = is_background_session(
                                        cur_rec,
                                        origin=resolved_origin,
                                        extra_env=sess.extra_env,
                                    )
                                    has_card = _coreagent_has_unanswered_card(sess.session_id)
                                    if is_bg and not has_card:
                                        if onto_turn_seq is not None:
                                            onto_svc.complete_turn_if_current(
                                                sess.session_id,
                                                turn_seq=onto_turn_seq,
                                                target_state="completed",
                                            )
                                        else:
                                            onto_svc.terminate_agent_session(
                                                session_id=sess.session_id,
                                                terminal_status="completed",
                                            )
                                    else:
                                        resolved_waiting_reason = (
                                            "pending_decision_card" if has_card else "end_turn"
                                        )
                                        if onto_turn_seq is not None:
                                            onto_svc.complete_turn_if_current(
                                                sess.session_id,
                                                turn_seq=onto_turn_seq,
                                                target_state="awaiting_input",
                                                waiting_reason=resolved_waiting_reason,
                                            )
                                        else:
                                            onto_svc.yield_awaiting_input(
                                                session_id=sess.session_id,
                                                waiting_reason=resolved_waiting_reason,
                                            )
                try:
                    import inspect

                    from frago.server.services import workbench_queue

                    fn = workbench_queue.schedule_auto_inject_after_settle
                    sig = inspect.signature(fn)
                    if "turn_seq" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    ):
                        fn(sess.session_id, turn_seq=completed_seq)
                    else:
                        fn(sess.session_id)
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "coreagent 轮次结束触发队列注入失败（session=%s）",
                        sess.session_id,
                        exc_info=True,
                    )
                sess.turn_done.set()
    except Exception:  # noqa: BLE001 — 读线程崩了不该静默
        logger.warning("读 coreagent stdout 时出错（session=%s）", sess.session_id, exc_info=True)
    finally:
        # 进程没了（自己退的、被杀的、收掉的）。把这一场退回 absent，下一句话重新起。
        was_busy_unclosed = False
        exit_onto_turn_seq: int | None = None
        with sess.lock:
            if sess.proc is proc:
                was_busy_unclosed = sess.state in ("busy", "starting") and not sess.closed
                if was_busy_unclosed:
                    exit_onto_turn_seq = sess.onto_turn_seqs.pop(sess.turn_seq, None)
                sess.proc = None
                sess.state = "absent"
                sess.idle_since = None
                sess.in_flight = 0
                sess.in_flight_turns.clear()
        sess.turn_done.set()  # 别让正在等的人一直等下去
        if was_busy_unclosed:
            _reconcile_ontology_on_interrupt(
                sess,
                reason="coreagent_process_exited",
                is_alive=False,
                onto_turn_seq=exit_onto_turn_seq,
            )
        logger.info("coreagent 进程结束了（session=%s）", sess.session_id)


def _feed_loop(sess: _Session) -> None:
    """顺序把队列里的句子写进 stdin，写完就走——不等这一轮跑完。

    从前这里写完要等这一轮的 result 才写下一条：一轮跑多久，后面的话就压多久。CoreAgent
    的一轮可以跑十几分钟，人趁它干活时改主意、追加一句，全被压到整件事做完之后才被读到。
    内核那一侧现在每一轮开跑前都会取一次 stdin（常驻模式的「中途插话」，见 loop.rs 的
    `Interjections`），所以忙的时候写进去的话当轮就接得上。

    串行没变：内核一次只跑一轮，写进去的两句话要么接进同一轮，要么排在下一轮，不并行。
    """
    while True:
        if sess.closed:
            return  # 这一场被叫停了：别再去碰那具已经收掉的进程
        if sess.feeder is not threading.current_thread():
            return  # 这一具进程已经换过喂料线程了（回收后又起了一次），老的退出去
        prompt = sess.pending.get()
        if prompt is _WAKE:
            continue
        _feed_one(sess, prompt)


def _janitor_loop(sess: _Session) -> None:
    """按点看一眼这一场：卡住的那一轮放开，闲够了的进程回收。

    从前这两件事挂在喂料线程「等 queue 超时」上——一轮跑完才轮到看一眼。投喂那条路现在
    纯粹是「有话才动」，这类按时的活另起一条，免得把它拖回轮询。
    """
    while True:
        if sess.closed or sess.janitor is not threading.current_thread():
            return
        time.sleep(_JANITOR_INTERVAL_S)
        _sweep(sess)


def _wake_feeder(sess: _Session) -> None:
    """把可能正阻塞在队列上的喂料线程叫醒，让它看见 ``closed`` 自己退出。

    叫停与停机都要叫一声，否则那条线程会一直挂在队列上，直到这个进程结束。
    """
    # 队满说明它有话要处理，醒了自然会看见 closed，叫停本身不该为这个失败。
    with contextlib.suppress(queue.Full):
        sess.pending.put_nowait(_WAKE)


def _sweep(sess: _Session) -> None:
    """闲着的时候过一遍：真正无进展卡住的一轮放开，闲够了的进程回收。

    - ``busy`` 态以 ``last_progress_at`` 判静默超时：只要内核仍在持续产出工具调用/结果等
      stdout 进展事件，长程任务不受 ``TURN_TIMEOUT_S`` 一刀切中断；
    - 触发静默超时释放到 ``idle`` 时，显式将 ``idle_since`` 与 ``touched_at`` 重置为 ``now``，
      彻底解耦超时兜底与空闲回收，杜绝次秒误杀活跃/刚超时的进程；
    - ``idle`` 态仅按独立的 ``idle_since``（缺省回退 ``touched_at``）满 ``IDLE_EVICT_S``
      后回收，确保真正僵死无响应且长期无人理会的进程仍能兜底收口。
    """
    now = time.time()
    timed_out_starting_sid: str | None = None
    timed_out_busy_info: tuple[int | None, float, str] | None = None
    dead_busy_onto_seq: int | None = None
    dead_busy = False
    evicted_idle_onto_seq: int | None = None
    evicted_idle = False
    with sess.lock:
        if sess.pending.qsize() > 0 or sess.pending_turns:
            return  # 刚有新话：马上就去取，不在这儿动状态
        if sess.state == "starting":
            if _proc_has_exited(sess.proc):
                _reclaim(sess)
                return
            if now - sess.touched_at <= 60.0:
                return
            if sess.in_flight > 0:
                sess.state = "busy"
                sess.touched_at = now
                sess.last_progress_at = now
                sess.idle_since = None
                return
            logger.warning("coreagent 启动超时未就绪，回收窗格（session=%s）", sess.session_id)
            _reclaim(sess)
            sess.turn_done.set()
            timed_out_starting_sid = sess.session_id
        elif sess.state == "busy":
            if _proc_has_exited(sess.proc):
                dead_busy_onto_seq = sess.onto_turn_seqs.pop(sess.turn_seq, None)
                sess.in_flight = 0
                sess.in_flight_turns.clear()
                _reclaim(sess)
                sess.turn_done.set()
                dead_busy = True
            else:
                silent_s = now - sess.last_progress_at
                if silent_s <= TURN_TIMEOUT_S:
                    return
                # 连续 TURN_TIMEOUT_S 没有任何进展输出：释放忙碌锁、解耦 idle_since，让下一句可介入，
                # 同时保留进程满 IDLE_EVICT_S 后再兜底回收。
                logger.warning(
                    "这一轮连续 %.0fs 无任何进展，按静默超时处理（session=%s turn_seq=%s）",
                    silent_s,
                    sess.session_id,
                    sess.turn_seq,
                )
                onto_tseq = sess.onto_turn_seqs.pop(sess.turn_seq, None)
                timed_out_busy_info = (onto_tseq, silent_s, sess.cwd)
                sess.state = "idle"
                sess.idle_since = now
                sess.touched_at = now
                sess.in_flight = 0
                sess.in_flight_turns.clear()
                sess.turn_done.set()
        elif sess.state == "idle":
            idle_anchor = sess.idle_since if sess.idle_since is not None else sess.touched_at
            if now - idle_anchor <= IDLE_EVICT_S:
                return
            # 闲够久了：把进程收掉，这一场退回 absent。下次来话重新起、重放一次历史。
            logger.info(
                "coreagent 空闲回收（session=%s idle_s=%.0f）",
                sess.session_id,
                now - idle_anchor,
            )
            evicted_idle_onto_seq = sess.onto_turn_seqs.get(sess.turn_seq)
            _reclaim(sess)
            evicted_idle = True
        else:
            return

    if timed_out_starting_sid:
        with contextlib.suppress(Exception):
            from frago.session.service import can_write_ontology_store, get_default_session_service

            onto_svc = get_default_session_service()
            if can_write_ontology_store(onto_svc):
                rec = onto_svc.get_session(timed_out_starting_sid)
                if rec is not None and rec.lifecycle_state in ("running", "queued"):
                    onto_svc.store.batch_reconcile_states(
                        [(timed_out_starting_sid, "error", "coreagent_startup_timeout")]
                    )
    elif dead_busy:
        _reconcile_ontology_on_interrupt(
            sess,
            reason="coreagent_process_exited",
            is_alive=False,
            onto_turn_seq=dead_busy_onto_seq,
        )
    elif timed_out_busy_info is not None:
        onto_tseq, silent_s, cwd = timed_out_busy_info
        _note_turn_timeout(sess.session_id, cwd, silent_s)
        _reconcile_ontology_on_interrupt(
            sess,
            reason="coreagent_turn_silence_timeout",
            is_alive=True,
            onto_turn_seq=onto_tseq,
        )
    elif evicted_idle:
        _reconcile_ontology_on_interrupt(
            sess,
            reason="coreagent_idle_evicted",
            is_alive=False,
            onto_turn_seq=evicted_idle_onto_seq,
        )


def _feed_one(sess: _Session, prompt: str) -> None:
    """把这一句写进那一场的 stdin。写不进去就放回队列，交给下一趟。"""
    # 写之前再取一次锁：进程可能在上一步和这一步之间没了。
    with sess.lock:
        proc = sess.proc
        if proc is None or proc.stdin is None or proc.stdin.closed:
            # 进程这一会儿没了（崩溃、被外部杀掉、刚被回收）。这一句不能吞：
            # 放回队列，让下一轮重新起进程时先处理它。
            logger.warning("这一场没有活进程，把这句话放回队列（session=%s）", sess.session_id)
            sess.pending.put(prompt)
            time.sleep(1.0)
            return
        now = time.time()
        if sess.state != "busy":
            # 这一场正闲着：这一句开新一轮，状态与交卷标志都归它。已经忙着的就只是往里
            # 递一句——那一轮的交卷标志照旧归它自己，别被人递话这件事清掉。
            sess.state = "busy"
            sess.idle_since = None
            sess.last_result.clear()
            sess.turn_done.clear()
        sess.touched_at = now
        sess.last_progress_at = now
        seq = sess.pending_turns.pop(0) if sess.pending_turns else sess.turn_seq
        if seq <= 0:
            sess.turn_seq += 1
            seq = sess.turn_seq
        try:
            proc.stdin.write(_user_line(prompt) + "\n")
            proc.stdin.flush()
            sess.in_flight += 1
            sess.in_flight_turns.append(seq)
        except (BrokenPipeError, ValueError, OSError):
            logger.warning("往这一场写话失败，进程多半已经没了（session=%s）", sess.session_id)
            sess.pending.put(prompt)
            sess.pending_turns.append(seq)
            _reclaim(sess)


_RECORDED_ERROR_KINDS: frozenset[str] = frozenset({
    "llm",
    "timeout",
    "max_rounds",
    "empty_answer",
    "context_full",
    "stdin_closed",
})
_PRE_RECORD_ERROR_KINDS: frozenset[str] = frozenset({
    "usage",
    "credential",
})


def _turn_recorded_in_transcript(
    session_id: str, got: dict[str, object], prompt: str = ""
) -> bool:
    """判定这一轮失败收场时，用户的发言与收场交接是否已经落盘写入了会话记录（.jsonl）。

    - ``usage`` / ``credential``（以及 ``rounds == 0`` 的 ``hook_stopped``）发生在内核
      ``loop.rs`` 写入 ``user_prompt`` 之前，盘上没有这一句，必须抛 :class:`CoreAgentUnavailable`
      让前端把文字退回输入框，避免吞掉用户打的字。
    - 一旦进入主循环（``rounds >= 1``，或 ``error_kind`` 属于 ``llm / timeout / max_rounds /
      empty_answer / context_full / stdin_closed``，或错误文本以 ``LLM call `` 开头），
      ``user_prompt`` 与 ``handover`` 错误详情均已落盘写入 ``.jsonl``，页面会话流直接可见，
      绝不能再按「未送达」退回输入框导致重复发送。
    """
    error_kind = str(got.get("error_kind") or "").strip().lower()
    if error_kind in _PRE_RECORD_ERROR_KINDS:
        return False
    rounds = got.get("rounds")
    if isinstance(rounds, int) and rounds >= 1:
        return True
    if error_kind in _RECORDED_ERROR_KINDS:
        return True
    err_text = str(got.get("error") or "")
    if err_text.startswith("LLM call ") or "reached max rounds" in err_text:
        return True
    if error_kind == "hook_stopped" and (rounds is None or rounds == 0):
        return False
    if prompt.strip():
        with contextlib.suppress(Exception):
            from frago.session import coreagent_store

            path = coreagent_store.find_session_file(session_id)
            if path is not None and path.is_file():
                tail = path.read_text(encoding="utf-8", errors="replace")[-16384:]
                if prompt.strip() in tail:
                    return True
    return False


def _enqueue(sess: _Session, prompt: str) -> None:
    """把一句话排进这一场。满了就当场拒——唯一该拦下的情形。"""
    external_live = False
    with contextlib.suppress(Exception):
        from frago.server.services import workbench_queue

        external_live = (
            not workbench_queue.is_server_process()
            and has_external_live_session(sess.session_id)
        )
    if external_live:
        raise CoreAgentBusy(
            f"会话 {sess.session_id} 正由外部宿主进程（frago server）托管运行，禁止从短命子进程抢占重起"
        )
    with sess.lock:
        if sess.reload_on_idle and sess.state in ("idle", "absent") and sess.pending.qsize() == 0:
            sess.reload_on_idle = False
            if sess.proc is not None:
                _reclaim(sess)
        try:
            sess.pending.put_nowait(prompt)
        except queue.Full:
            raise CoreAgentBusy(
                f"这一场排了 {QUEUE_MAX} 句还没轮到，等它答完再说（排满时当场拒绝，"
                "不丢你已经发出去的话）"
            ) from None
        now = time.time()
        sess.touched_at = now
        sess.last_progress_at = now
        sess.idle_since = None
        sess.turn_seq += 1
        enqueued_turn_seq = sess.turn_seq
        sess.pending_turns.append(enqueued_turn_seq)
        sess.last_result.clear()
        sess.turn_done.clear()
        with contextlib.suppress(Exception):
            from frago.server.services import workbench_queue

            workbench_queue.sync_turn_seq(sess.session_id, enqueued_turn_seq)
        if sess.proc is None:
            _spawn(sess)
        sess.state = "busy"
    with contextlib.suppress(Exception):
        import os

        from frago.session.service import get_default_session_service
        from frago.session.store import DEFAULT_SESSION_STORE_PATH

        onto_svc = get_default_session_service()
        if (
            onto_svc.store.store_path != DEFAULT_SESSION_STORE_PATH
            or not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            started_rec = onto_svc.start_turn(
                sess.session_id,
                agent_kernel_id="coreagent",
                origin=_resolve_coreagent_origin(sess, onto_svc),
            )
            with sess.lock:
                sess.onto_turn_seqs[enqueued_turn_seq] = int(started_rec.turn_seq)
                for stale_k in [k for k in sess.onto_turn_seqs if k < enqueued_turn_seq - 64]:
                    sess.onto_turn_seqs.pop(stale_k, None)


def _wait_for_turn(sess: _Session, wait_s: float) -> dict[str, object]:
    """等这一轮出结论，最多等 ``wait_s``。到时还没完就交出眼下这份（多半是空的）。"""
    deadline = time.time() + wait_s
    while time.time() < deadline:
        with sess.lock:
            state = sess.state
            got = dict(sess.last_result)
        if got and state in ("idle", "absent"):
            return got
        # 喂料线程可能先看到 closed 退出，队列里只剩唤醒它的哨兵。
        if state == "absent" and (sess.closed or sess.pending.qsize() == 0):
            return {}  # 进程没了、也没有下一句在跑：等下去不会有结论
        time.sleep(0.1)
    with sess.lock:
        return dict(sess.last_result)


def send(
    session_id: str,
    prompt: str,
    *,
    cwd: str,
    title: str | None = None,
    profile_id: str | None = None,
    surface: str | None = None,
    extra_env: dict[str, str] | None = None,
    wait_s: float = WAIT_S,
    on_submitted: Callable[[], None] | None = None,
) -> SessionActivation:
    """把这句话排给这一场，最多等 ``wait_s``，到点先回「在跑」。

    排满（:class:`CoreAgentBusy`）当场抛出——这是唯一该拦下的情形。等到了而这一轮是失败
    收场，抛 :class:`CoreAgentUnavailable`：失败得早的那几种（没配连接、内核不在）压根没在
    会话记录里留下任何一行，页面上除了这句抛出来的话没有别的线索。等不到就只记日志：那时
    记录里已经有行在写了，人看得见。
    """
    is_op = _is_desktop_operator_session(session_id, prompt)
    with contextlib.suppress(Exception):
        from frago.server.services import stage_orchestrator

        if is_op:
            stage_orchestrator.ensure_speech_summarizer(session_id, cwd=cwd)
        else:
            stage_orchestrator.maybe_ensure_desktop_operator_speech(session_id, cwd=cwd)
    sess = _session_for(
        session_id,
        cwd,
        title,
        profile_id=profile_id,
        unattended=_is_director_prompt(prompt) or is_op,
        desktop_operator=is_op,
        surface=surface,
        extra_env=extra_env,
    )
    _enqueue(sess, prompt)
    if on_submitted is not None:
        with contextlib.suppress(Exception):
            on_submitted()
    got = _wait_for_turn(sess, wait_s)
    if not got:
        logger.info("coreagent turn still running after %ss (session=%s)", wait_s, session_id)
        return SessionActivation(session_id=session_id, status="activating", text="")
    error = got.get("error")
    if error:
        if not _turn_recorded_in_transcript(session_id, got, prompt):
            raise CoreAgentUnavailable(str(error))
        logger.warning(
            "coreagent turn ended with error after recording prompt (session=%s error_kind=%s rounds=%s): %s",
            session_id,
            got.get("error_kind"),
            got.get("rounds"),
            error,
        )
        return SessionActivation(
            session_id=session_id, status="activating", text=str(error)
        )
    return SessionActivation(
        session_id=session_id, status="activating", text=str(got.get("text") or "")
    )


def send_queued(
    session_id: str,
    prompt: str,
    *,
    cwd: str,
    title: str | None = None,
    profile_id: str | None = None,
    surface: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> str:
    """同 :func:`send`，但一步都不等：排上就返回，投喂在后台做。

    排满仍当场抛 :class:`CoreAgentBusy`——「收不下」必须当场回给页面，NEVER 收下再在后台
    静默地把它丢掉。返回喂料线程名，便于日志对号。
    """
    is_op = _is_desktop_operator_session(session_id, prompt)
    with contextlib.suppress(Exception):
        from frago.server.services import stage_orchestrator

        if is_op:
            stage_orchestrator.ensure_speech_summarizer(session_id, cwd=cwd)
        else:
            stage_orchestrator.maybe_ensure_desktop_operator_speech(session_id, cwd=cwd)
    sess = _session_for(
        session_id,
        cwd,
        title,
        profile_id=profile_id,
        unattended=_is_director_prompt(prompt) or is_op,
        desktop_operator=is_op,
        surface=surface,
        extra_env=extra_env,
    )
    _enqueue(sess, prompt)
    return sess.feeder.name if sess.feeder else f"coreagent-queue-{session_id[:16]}"


def _terminate(proc: subprocess.Popen) -> None:
    """关 stdin 让内核自己收场，等不到再一级一级动硬的（见 :func:`_let_it_go`）。"""
    _let_it_go(proc, _STOP_GRACE_S, "叫停")


def _collect_pending(sess: _Session) -> list[str]:
    """取出排队中尚未投喂给子进程的文本（不再静默作废，交给持久化队列保留）。"""
    items: list[str] = []
    while True:
        try:
            item = sess.pending.get_nowait()
            if isinstance(item, str) and item.strip():
                items.append(item)
        except queue.Empty:
            break
    return items


def _preserve_pending(session_id: str, cwd: str, prompts: list[str]) -> int:
    """将未投喂的消息依次转存，等会话恢复后再投喂。"""
    saved = 0
    for prompt in prompts:
        try:
            from frago.server.services import workbench_queue

            workbench_queue.enqueue(
                session_id, text=prompt, prompt=prompt, cwd=cwd, auto_schedule=False
            )
        except Exception:  # noqa: BLE001
            logger.warning("转存待发消息失败（session=%s）", session_id, exc_info=True)
        else:
            saved += 1
    return saved


def _note_stopped(
    session_id: str, cwd: str, by: str, busy: bool, preserved: int
) -> None:
    """往会话记录里补一行：这一场是被人停的，顺带交代保留了几条队列任务。"""
    from frago.session import coreagent_store

    try:
        path = coreagent_store.find_session_file(session_id)
        if path is None:
            return
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        what = "正在跑的那一轮当场终止，这一轮没有结论" if busy else "当时没有在跑的一轮"
        if preserved:
            what += f"；另有 {preserved} 条排队任务已完整保留，后续恢复时会自动接上"
        row = {
            "type": "system",
            "subtype": "informational",
            "level": "warning",
            "isMeta": True,
            "content": f"这一场由{by}在 {when} 停下：{what}。",
            "sessionId": session_id,
            "cwd": cwd,
            "timestamp": when,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("往会话记录里写「被停」那一行失败（session=%s）", session_id, exc_info=True)


def stop(session_id: str, *, by: str = "页面上的人") -> dict[str, object]:
    """把这一场正在跑的那一轮当场停下。

    **统一保留并挂起契约（Gate 4）**：彻底废除旧版丢弃队列语义；尚未写入子进程的排队
    任务将完整保留并落盘到 ``workbench-queue.json``，供新轮次稳定后继续执行。
    """
    with _sessions_lock:
        sess = _sessions.pop(session_id, None)
    with contextlib.suppress(Exception):
        from frago.server.services import stage_orchestrator

        stage_orchestrator.cleanup_presenter(session_id)
    if sess is None:
        return {"running": False, "stopped": False, "busy": False, "dropped": 0}

    with sess.lock:
        busy = sess.state == "busy"
        proc = sess.proc
        sess.proc = None
        sess.state = "absent"
        sess.closed = True
        in_flight_extra = max(0, sess.in_flight - 1)
        sess.in_flight = 0
        if proc is not None:
            _terminate(proc)
        preserved_prompts = _collect_pending(sess)
        _wake_feeder(sess)  # 让挂在队列上的喂料线程看见 closed，自己退出去
        sess.turn_done.set()  # 正在等这一轮的人别再等下去
        cwd = sess.cwd

    preserved_count = _preserve_pending(session_id, cwd, preserved_prompts) + in_flight_extra

    if proc is not None:
        _note_stopped(session_id, cwd, by, busy, preserved_count)
    logger.info(
        "coreagent 叫停（session=%s busy=%s pid=%s preserved=%s）",
        session_id,
        busy,
        getattr(proc, "pid", None),
        preserved_count,
    )
    return {
        "running": proc is not None,
        "stopped": proc is not None,
        "busy": busy,
        "dropped": 0,
        "preserved": preserved_count,
    }


def evict_session(session_id: str) -> bool:
    """平滑驱逐指定 coreagent 常驻会话（供渠道改绑或空闲回收调用）。"""
    with _sessions_lock:
        sess = _sessions.pop(session_id, None)
    if sess is None:
        return False
    with sess.lock:
        proc = sess.proc
        sess.proc = None
        sess.state = "absent"
        sess.closed = True
        sess.in_flight = 0
        try:
            pending = _collect_pending(sess)
        finally:
            _wake_feeder(sess)
            sess.turn_done.set()
    preserved = _preserve_pending(session_id, sess.cwd, pending)
    if proc is not None:
        _terminate(proc)
    logger.info("coreagent 驱逐（session=%s preserved=%s）", session_id, preserved)
    return True


def recycle_for_model_change(reason: str = "model_switch") -> dict[str, int]:
    """当全局 Profile、角色绑定或模型配置变更时，平滑回收常驻的 CoreAgent 进程。

    - 对当前处于 ``idle``（或 ``starting`` 且无排队/在途消息）的常驻会话：当场调用 :func:`_reclaim`
      优雅关闭旧进程，并清空残留 ``last_result`` 与旧 ``profile_id``，让下一条消息按新模型重起；
    - 对当前处于 ``busy``（或仍有排队/在途消息）的常驻会话：不强杀正在执行的轮次，
      标记 ``sess.reload_on_idle = True``，在本轮交卷回到 ``idle`` 时立即回收。
    """
    with _sessions_lock:
        all_sessions = list(_sessions.values())
    reclaimed = 0
    deferred = 0
    for sess in all_sessions:
        with sess.lock:
            sess.profile_id = None
            sess.last_result.clear()
            if sess.proc is None or sess.state == "absent":
                sess.reload_on_idle = False
                continue
            if sess.state == "idle" and sess.pending.qsize() == 0 and sess.in_flight == 0:
                logger.info(
                    "模型配置变更（%s），回收空闲 coreagent 进程（session=%s pid=%s）",
                    reason,
                    sess.session_id,
                    sess.proc.pid,
                )
                sess.reload_on_idle = False
                _reclaim(sess)
                reclaimed += 1
            else:
                sess.reload_on_idle = True
                deferred += 1
                logger.info(
                    "模型配置变更（%s），标记忙碌 coreagent 会话在本轮结束后回收（session=%s state=%s）",
                    reason,
                    sess.session_id,
                    sess.state,
                )
    return {"reclaimed": reclaimed, "deferred": deferred}


def shutdown(*, grace_s: float = 2.0) -> None:
    """把全部常驻进程收掉（server 停机 / 信号退出用），同步清理托管的 tmux 窗格并收口运行态。"""
    import atexit as _atexit  # noqa: F401

    with _sessions_lock:
        all_sessions = list(_sessions.values())
        _sessions.clear()
    if not all_sessions:
        return

    reap_targets: list[tuple[str, bool, Any]] = []
    for sess in all_sessions:
        with sess.lock:
            was_running = sess.state in ("busy", "starting")
            sess.closed = True
            _wake_feeder(sess)
            if sess.unattended:
                with contextlib.suppress(Exception):
                    from frago.server.services import stage_orchestrator

                    stage_orchestrator.cleanup_presenter(sess.session_id)
            proc = sess.proc
            sess.proc = None
            sess.state = "absent"
            sess.turn_done.set()
            if proc is not None:
                with contextlib.suppress(Exception):
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.close()
                reap_targets.append((sess.session_id, was_running, proc))
            elif was_running:
                reap_targets.append((sess.session_id, True, None))

    per_proc_grace = min(max(0.2, float(grace_s)), float(_REAP_GRACE_S))
    interrupted_sids: list[str] = []
    for sid, was_running, proc in reap_targets:
        if was_running:
            interrupted_sids.append(sid)
        if proc is not None:
            with contextlib.suppress(Exception):
                _let_it_go(proc, per_proc_grace, "停机清理")

    if interrupted_sids:
        with contextlib.suppress(Exception):
            from frago.session.service import can_write_ontology_store, get_default_session_service

            onto_svc = get_default_session_service()
            if can_write_ontology_store(onto_svc):
                updates = []
                for sid in interrupted_sids:
                    rec = onto_svc.get_session(sid)
                    if rec is not None and rec.lifecycle_state in ("running", "queued"):
                        updates.append((sid, "error", "server_shutdown_interrupted"))
                if updates:
                    onto_svc.store.batch_reconcile_states(updates)


_atexit_mod.register(shutdown)
