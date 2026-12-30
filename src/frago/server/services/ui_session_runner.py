"""WebUI 会话驱动后端 —— 把会话工作台的输入接到常驻 tmux 会话。

spec 20260625-webui-session-lifecycle-mediator / Phase 1：页面对某个会话发消息时，
不再走杀进程重启式的 send_message_attached，而是经一个 UI 专用 runner 把消息透传进
一个常驻 tmux 会话——活会话直接 send（保上下文）、冷/被驱逐会话由
WarmSessionPool resume 重建后再 send。

驱动哪一家由**每一轮**的调用方给（``send(..., agent_type=...)``），不再是构造时钉死的
一个 claude：三家的会话摆在同一份清单里，发送这条通道得能按会话所属的那一家去续接。
判家族与查工作目录在 ``session_send`` 里做完，本类只管把结果透传给 pool。

设计要点（对齐 spec Design Principles）：
- **独立 pool 实例**：本 runner 持有自己的 WarmSessionPool，NEVER 复用 PA 的
  PaTmuxRunner pool，避免 UI 驾驶驱逐或串扰 PA 的常驻会话。
- **上限可配**：pool 的 max_size 取自 ~/.frago/config.json 的
  webui_sessions.max_resident（缺省 10，由 config_manager 缺省自愈保证存在）。
- **激活态语义**：send 返回 SessionActivation。投喂前 pool 已持有该会话 → "ready"
  （零冷启动直送）；否则本轮触发冷启动 resume → "activating"（页面据此显示进度条）。

本类只薄封装 WarmSessionPool，NEVER 重写 driver/pool/transcript（母 spec 已落地）。
Phase 2 的空闲回收（idle eviction）落在 ``evict_idle`` + 模块级 ``_idle_age``
（静默多久，锚点是会话在池里的最后活动时刻）与 ``_turn_finished``（停没停，三家各问
各的档案），巡检的周期触发在 ``ui_session_lifecycle``。
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from frago.agent_driver.pane_lock import pane_write_lock
from frago.agent_driver.pool import WarmSessionPool
from frago.agent_driver.tmux_session import TmuxSendError
from frago.session import agy_store  # noqa: F401 - 外部单测打桩兼容

if TYPE_CHECKING:
    from frago.agent_driver.tmux_session import TmuxAgentSession

logger = logging.getLogger(__name__)


@dataclass
class SessionActivation:
    """一次 UI 投喂的激活结果。

    session_id 即 claude 的 jsonl 会话 id。status 反映本轮是否经历了冷启动：
    - ready      : 投喂前会话已常驻，直接 send（保上下文，零冷启动）。
    - activating : 投喂前会话为冷/被驱逐，本轮触发 pool resume 重建后投喂。
    text 为 tmux 一轮 send→done 的归一化答案文本（页面内容仍以 jsonl 为权威）。
    """

    session_id: str
    status: Literal["ready", "activating"]
    text: str


def _accepts_kw(fn: object, kw: str) -> bool:
    """探测目标函数是否显式声明了指定关键字参数，兼容未带该参数的历史测试替身（含仅转发 **kwargs 的子类）。"""
    try:
        sig = inspect.signature(fn)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return kw in sig.parameters


class UiSessionRunner:
    """把 WebUI 一轮 send→answer 跑进常驻 tmux 会话的薄封装（UI 专用）。"""

    def __init__(
        self,
        *,
        pool: WarmSessionPool | None = None,
        max_size: int | None = None,
        cwd: str | None = None,
        agent_type: str = "claude",
    ) -> None:
        if pool is None:
            if max_size is None:
                # 上限取自 config.json -> webui_sessions.max_resident（缺省自愈保证存在）。
                from frago.init.config_manager import load_config

                max_size = load_config().webui_sessions.max_resident
            pool = WarmSessionPool(
                max_size=max_size,
                default_env={"FRAGO_SURFACE": "webui"},
                reconcile_idle=reconcile_pooled_session_idle,
                async_evict=True,
            )
        self._pool = pool
        self._cwd = cwd or str(Path.home())
        self._agent_type = agent_type

    def send(
        self,
        session_id: str,
        text: str,
        *,
        agent_type: str | None = None,
        cwd: str | None = None,
        timeout_s: float = 180.0,
        native_session_id: bool = True,
        profile_env: dict[str, str] | None = None,
        model: str | None = None,
        on_stage: Callable[[str], None] | None = None,
        on_submitted: Callable[[], None] | None = None,
        require_existing_session: bool = False,
    ) -> SessionActivation:
        """向该 session_id 的常驻会话投喂一轮，返回激活态。

        投喂前 pool 已持有活会话 → 直接 send，status="ready"；否则 pool 会 resume
        重建该会话后再 send，status="activating"。阻塞调用（tmux + 轮询），调用方应
        在线程里跑以免阻塞事件循环。

        ``agent_type`` 是这场会话属于哪一家（claude / opencode / codex），由调用方按
        会话编号判定后传入；不给时退回构造时的缺省。**判错家等于静默开新会话**：
        把 codex 的编号交给 claude driver 不会报错，claude 会拿它当一个没见过的
        ``--session-id`` 当场开一场空白会话，原来那场一个字没动。

        ``native_session_id`` 缺省为真：页面清单里那些编号本来就是各家自己的真实会话
        编号，原样交给 driver、不派生，冷启动才续得回原会话。只有"页面新建一场编号由
        agent 自己分配的会话"（codex / opencode）才传假——那一刻 frago 手上只有自己
        mint 的一个把手，真编号要等会话起来后认领。
        """
        was_warm = self._pool.has(session_id)
        run_kwargs: dict[str, object] = {
            "agent_type": agent_type or self._agent_type,
            "session_id": session_id,
            "cwd": cwd or self._cwd,
            "native_session_id": native_session_id,
            "timeout_s": timeout_s,
            "origin": "human",
        }
        if _accepts_kw(self._pool.run, "env"):
            merged_env = {"FRAGO_SURFACE": "webui"}
            if profile_env:
                merged_env.update(profile_env)
            run_kwargs["env"] = merged_env
        if model and _accepts_kw(self._pool.run, "model"):
            run_kwargs["model"] = model
        if on_stage is not None and _accepts_kw(self._pool.run, "on_stage"):
            run_kwargs["on_stage"] = on_stage
        if on_submitted is not None and _accepts_kw(self._pool.run, "on_submitted"):
            run_kwargs["on_submitted"] = on_submitted
        if require_existing_session and _accepts_kw(self._pool.run, "require_existing_session"):
            run_kwargs["require_existing_session"] = True
        try:
            result = self._pool.run(text, **run_kwargs)
        except TmuxSendError as exc:
            logger.warning(
                "ui session send aborted: submit unconfirmed (session=%s, agent=%s): %s",
                session_id,
                agent_type or self._agent_type,
                exc,
            )
            raise
        # 对齐本体 HarnessTurnProcess (drive_agent_turn) 后置条件契约：
        # 终态为 error，或同步等待（timeout_s > 0）下以 timeout 收场的回合，
        # 绝不可伪造为成功的 SessionActivation 返回 200 OK，否则前端会清空草稿并静默吞掉整轮消息。
        if result.status == "error":
            detail = (result.text or "").strip() or "会话执行异常中止"
            with contextlib.suppress(Exception):
                import os

                from frago.session.service import get_default_session_service
                from frago.session.store import DEFAULT_SESSION_STORE_PATH

                onto_svc = get_default_session_service()
                if (
                    onto_svc.store.store_path != DEFAULT_SESSION_STORE_PATH
                    or not os.environ.get("PYTEST_CURRENT_TEST")
                ):
                    target_ids: list[str] = [session_id]
                    aliases_fn = getattr(self._pool, "aliases_for", None)
                    if callable(aliases_fn):
                        for alias_id in aliases_fn(session_id):
                            if alias_id and alias_id not in target_ids:
                                target_ids.append(alias_id)
                    for target_sid in target_ids:
                        onto_svc.reconcile_session_lifecycle(
                            target_sid,
                            agent_kernel_id=agent_type or self._agent_type,
                            origin="web",
                            is_alive=False,
                            observed_error=detail,
                        )
            raise RuntimeError(detail)
        if result.status == "needs_input":
            turn_reason = getattr(result, "reason_code", None)
            if turn_reason:
                from frago.agent_driver.startup_readiness import diagnose_harness_startup_block
                from frago.ontology import (
                    is_human_action_startup_failure,
                    render_startup_failure_notice,
                )

                if is_human_action_startup_failure(turn_reason):
                    eff_kernel = agent_type or self._agent_type
                    diag_reason = str(turn_reason)
                    notice = render_startup_failure_notice(
                        diag_reason,
                        surface="webui_workbench",
                        kernel_display_name=None,
                    )
                    with contextlib.suppress(Exception):
                        diag = diagnose_harness_startup_block(
                            agent_kernel_id=eff_kernel,
                            delivery_surface="webui_workbench",
                            pane_tail=str(result.text or result.raw_delta or ""),
                            explicit_reason_code=diag_reason,
                            notice_kernel_label="",
                        )
                        diag_reason = str(diag.get("reason_code") or diag_reason)
                        notice = str(diag.get("notice") or notice)
                    raise TmuxSendError(
                        session_id,
                        notice,
                        tmux_name=str(getattr(result, "tmux_name", "") or ""),
                        tail=str(result.raw_delta or result.text or "")[-400:],
                        error_kind="startup_auth_or_trust_blocked",
                        reason_code=diag_reason,
                    )
        if timeout_s > 0 and result.status == "timeout":
            logger.warning(
                "ui session send timed out (session=%s, agent=%s, timeout_s=%s)",
                session_id,
                agent_type or self._agent_type,
                timeout_s,
            )
            raise TimeoutError(f"等待会话响应超时（{int(timeout_s)}s），请确认终端状态后重试")
        # 「接管」也是零冷启动：tmux 里那场本来就活着，池只是重新拿到了它的把手。
        # 报成 activating 等于凭空宣称付了十几秒重建的代价，而实际上一秒都没付。
        adopted = getattr(self._pool.peek(session_id), "adopted", False)
        status: Literal["ready", "activating"] = (
            "ready" if (was_warm or adopted) else "activating"
        )
        return SessionActivation(
            session_id=session_id, status=status, text=result.text
        )

    def submit_when_idle(
        self,
        session_id: str,
        text: str,
        *,
        landed: Callable[[], bool],
        agent_type: str | None = None,
        cwd: str | None = None,
        native_session_id: bool = True,
        confirm_s: float = 30.0,
        poll_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        require_existing_session: bool = False,
    ) -> Literal["landed", "not_now"]:
        """会话空闲时把这段话打进去，等它出现在会话记录里；不等这一轮答完。

        **为什么非得空闲。** driver 判「回车生效了」看的是会话记录文件有没有变长——这条
        判据是按「空闲时送字」定的（见 claude driver 的 ``_SUBMIT_VERIFY_POLLS``）。会话
        正在干活时文件本来就一直在长，回车被吞了也会被判成提交成功。空闲判据与空闲回收
        共用 :func:`_turn_finished`：claude 那一家包括「输入框是空的」，所以也不会把话接在
        别人没发出去的字后面。

        **没等到就清掉自己打的字。** 留在输入框里，下一个按回车的人会把它连同自己的话
        一起交出去。清空走 driver 自己的 ``clear_input``（没有的那一家就不清）。

        阻塞调用，最长约 ``confirm_s`` 加一次提交的工夫，调用方在线程里跑。
        """
        acquire_kwargs: dict[str, object] = {
            "native_session_id": native_session_id,
            "origin": "human",
        }
        if _accepts_kw(self._pool.acquire, "env"):
            acquire_kwargs["env"] = {"FRAGO_SURFACE": "webui"}
        cold_submit_fn = getattr(self._pool, "acquire_or_cold_start_submit", None)
        if callable(cold_submit_fn):
            cold_kwargs = dict(acquire_kwargs)
            if require_existing_session and _accepts_kw(cold_submit_fn, "require_existing_session"):
                cold_kwargs["require_existing_session"] = True
            session, already_landed = cold_submit_fn(
                agent_type or self._agent_type,
                session_id,
                cwd or self._cwd,
                text,
                **cold_kwargs,
            )
            if already_landed:
                session.last_active_at = datetime.now(UTC)
                return "landed"
        else:
            if require_existing_session and _accepts_kw(self._pool.acquire, "require_existing_session"):
                acquire_kwargs["require_existing_session"] = True
            session = self._pool.acquire(
                agent_type or self._agent_type,
                session_id,
                cwd or self._cwd,
                **acquire_kwargs,
            )
        # 四重防竞态闸门（PM-RELEASE-20261217-AGY-QUEUE-STUCK-1）+ 跨池/跨进程物理窗格写锁：
        # 将最终空闲复核、一次性冷启动首拍豁免消费与 submit() 纳入同一物理窗格写锁 + _submit_lock 临界区，
        # 杜绝 PA/WebUI 双池实例及外部 CLI 并发交错打字，并防止冷启动新承载被已死旧进程的遗留后台任务死锁。
        pane_tmux = getattr(session, "tmux_name", None)
        with pane_write_lock(tmux_name=pane_tmux, session_id=session_id), session._submit_lock:
            if not reconcile_pooled_session_idle(
                session, allow_cold_start_exemption=True
            ):
                return "not_now"
            consume_cold_start = getattr(session, "consume_cold_start_exemption", None)
            if callable(consume_cold_start):
                consume_cold_start()
            try:
                session.driver.submit(session, text)
            except TmuxSendError as exc:
                logger.warning(
                    "ui session submit_when_idle aborted: submit unconfirmed (session=%s, agent=%s, kind=%s): %s",
                    session_id,
                    agent_type or self._agent_type,
                    getattr(exc, "error_kind", "other"),
                    exc,
                )
                clear = session.driver.clear_input
                if (
                    clear is not None
                    and getattr(exc, "error_kind", "other") not in ("view_drifted", "busy")
                ):
                    with contextlib.suppress(Exception):
                        clear(session)
                raise
        session.last_active_at = datetime.now(UTC)

        deadline = clock() + confirm_s
        while True:
            if landed():
                return "landed"
            if clock() >= deadline:
                break
            sleep(poll_s)

        clear = session.driver.clear_input
        if clear is not None:
            with (
                pane_write_lock(tmux_name=pane_tmux, session_id=session_id),
                session._submit_lock,
                contextlib.suppress(Exception),
            ):
                clear(session)
        return "not_now"

    def evict_idle(self, timeout_s: float) -> list[str]:
        """回收空闲超阈值的常驻会话——**停没停**看会话自己的记录，**停了多久**看池。

        「停没停」三家各问各的档案（见 :func:`_turn_finished`），「停了多久」一律从
        ``session.last_active_at`` 起算（见 :func:`_idle_age` 里那段事故说明）。任一
        问不出来、或本进程正驱动着这一轮，都返回 None，NEVER 被回收。返回被驱逐的
        session_id 列表。
        """
        now = datetime.now(UTC).timestamp()
        return self._pool.evict_idle(lambda session: _idle_age(session, now), timeout_s)

    def has(self, session_id: str) -> bool:
        """该会话当前是否常驻。"""
        return self._pool.has(session_id)

    def peek(self, session_id: str) -> TmuxAgentSession | None:
        """只读获取池中已常驻的会话对象（不触发重建、不刷新 LRU）。无则 None。"""
        peek_fn = getattr(self._pool, "peek", None)
        if callable(peek_fn):
            return peek_fn(session_id)
        return None

    def alias(self, alias_id: str, session_id: str) -> bool:
        """让认领来的原生编号也指向那一场常驻会话（见 ``WarmSessionPool.alias``）。"""
        return self._pool.alias(alias_id, session_id)

    def evict(self, session_id: str) -> bool:
        """驱逐该会话（kill tmux）。返回是否命中。"""
        return self._pool.evict(session_id)

    def detach(self, session_id: str) -> bool:
        """从热池摘除该会话句柄但不 kill tmux（选项 A 保全卡死现场用）。"""
        detach_fn = getattr(self._pool, "detach", None)
        if callable(detach_fn):
            return detach_fn(session_id) is not None
        return False

    def shutdown(self) -> None:
        """关闭全部常驻会话（server 停机用）。"""
        self._pool.shutdown()


def is_session_actively_driven(session: object) -> bool:
    """判断本进程当前是否正有活跃线程在 ``session.send()`` 调用栈内驱动该会话。

    对真实 ``TmuxAgentSession``（声明了布尔 ``_in_flight`` 属性）以 ``_in_flight`` 为准：
    - ``send()`` 运行期间为 ``True``，禁止并发投喂与空闲回收；
    - ``send()`` 超时退出后 ``_in_flight`` 归 ``False``，即便 ``status`` 仍保守滞留在
      ``"busy"`` / ``"timed_out"``，也允许后续经权威适配器探针交叉核验并自愈回 ``"idle"``。
    对未声明 ``_in_flight`` 的轻量测试替身（如 ``SimpleNamespace(status="busy")``），
    回退为 ``status == "busy"``。
    """
    in_flight = getattr(session, "_in_flight", None)
    if isinstance(in_flight, bool):
        return in_flight
    return getattr(session, "status", None) == "busy"


def reconcile_pooled_session_idle(
    session: TmuxAgentSession,
    *,
    allow_cold_start_exemption: bool = False,
) -> bool:
    """结合「是否活跃驱动中」与「权威适配器真实完成/空闲探针」判定会话是否可安全视作空闲。

    若上一轮同步发送超时退出后 ``session.status`` 滞留在 ``"busy"`` / ``"timed_out"``，
    但权威探针（``_turn_finished``）证实最新一轮已终结且终端真实空闲，则当场将
    ``session.status`` 自愈复位为 ``"idle"`` 并返回 ``True``，解除后续队列注入与空闲回收的永久卡死。
    """
    if is_session_actively_driven(session):
        return False
    finished = (
        _turn_finished(session, allow_cold_start_exemption=allow_cold_start_exemption)
        if allow_cold_start_exemption and _accepts_kw(_turn_finished, "allow_cold_start_exemption")
        else _turn_finished(session)
    )
    if not finished:
        return False
    prev_status = getattr(session, "status", None)
    if prev_status in ("busy", "timed_out"):
        with contextlib.suppress(Exception):
            session.status = "idle"
            if getattr(session, "last_active_at", None) is None:
                session.last_active_at = datetime.now(UTC)
        logger.info(
            "Reconciled stale pooled session status %s -> idle via authoritative probe (session=%s)",
            prev_status,
            getattr(session, "session_id", ""),
        )
    return True


def _idle_age(session: TmuxAgentSession, now: float) -> float | None:
    """这个常驻会话已经静默了多少秒；判不出来（还在干活 / 没有锚点）返回 None。

    **两个问题分开问，缺一个都不许回收。**

    一、*它停下来了吗*——三家各问各的档案，见 :func:`_turn_finished`。

    二、*停了多久*——锚点一律是 ``session.last_active_at``，也就是「这场会话在本池里
    自己的最后活动时刻」（``open()`` 与每轮 ``send()`` 结束时刷新）。

    **锚点 NEVER 取档案里的时间戳**，这是一条用事故换来的判据。工作台点开一场几小时
    前的旧会话时，走的是 ``--resume``：tmux 起来、接回旧 transcript、把提示词一块块
    投喂进去，前后十几秒。这十几秒里那份 transcript 一个字都没变——它最后一条记录本
    来就是几小时前的、而且状态是「已终结」。于是每 60 秒路过一次的巡检看到的是「已
    说完 + 闲了几小时」，远超阈值，当场把这场刚起来的会话 kill 掉：人点了发送、转了
    十几秒、会话没了，重试往往又好了。阈值调多大都救不了——旧 transcript 的年龄可以
    是任意大。PA 那条路早把这一条钉在 ``primary/lifecycle.py`` 的注释上了，工作台这
    条路一直没跟上，本函数就是来跟上的。

    本进程正活跃驱动着这一轮（``_in_flight=True``）时直接返回 None；若上一轮超时退出后
    ``status`` 滞留在 ``"busy"`` / ``"timed_out"``，则交由 :func:`reconcile_pooled_session_idle`
    经权威探针交叉核验，确已停妥即自愈回 ``"idle"`` 并恢复空闲计时。

    全程吞异常：判不出空闲只是这一轮不回收它，NEVER 让一次读盘失败把整趟巡检打死。
    """
    # 本进程正活跃驱动着这一轮 → 不是空闲，一个字都不用再问。
    if is_session_actively_driven(session):
        return None
    # 没有锚点就算不出静默多久——算不出就不回收（与"档案里没有终结时刻"同一档）。
    last_active = getattr(session, "last_active_at", None)
    if last_active is None:
        return None
    if not reconcile_pooled_session_idle(session):
        return None
    return now - last_active.timestamp()


def _is_ontology_error_settled(session: TmuxAgentSession, resolved_sid: str) -> bool:
    """检查本体层是否已将卡死轮次收口为 ``error`` 且其后尚无新轮次转录写入。"""
    try:
        from frago.server.services.workbench_queue import _get_ontology_error_settled_ts

        if _get_ontology_error_settled_ts(resolved_sid) is not None:
            return True
        raw_sid = getattr(session, "session_id", None)
        if raw_sid and str(raw_sid) != resolved_sid:
            return _get_ontology_error_settled_ts(str(raw_sid)) is not None
    except Exception:  # noqa: BLE001
        return False
    return False


def _turn_finished(
    session: TmuxAgentSession,
    *,
    allow_cold_start_exemption: bool = False,
) -> bool:
    """这场会话最新一轮确已终结且承载处于安全空闲态吗——统一委托 KernelSessionAdapter 契约。

    问会话所属适配器（probe_turn_completion + probe_harness_idle），彻底拔除末端 if/elif 特判。
    判不出一律 False。
    """
    driver = getattr(session, "driver", None)
    family = getattr(driver, "agent_type", None)
    if family is None:
        return False
    try:
        from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

        adapter = get_kernel_session_adapter(family)
        sid = session.session_id
        if family == "agy":
            from frago.session import agy_store

            sid = agy_store.get_binding(sid) or sid
        elif family == "codex":
            from frago.session import codex_store

            sid = codex_store.get_binding(sid) or sid
        elif family == "opencode":
            from frago.session import opencode_store

            sid = opencode_store.get_binding(sid) or sid

        pane = ""
        capture = getattr(session, "capture_pane", None)
        if callable(capture):
            try:
                pane = capture() or ""
            except Exception:
                pane = ""

        if _accepts_kw(adapter.probe_turn_completion, "pane_text"):
            completion = adapter.probe_turn_completion(sid, pane_text=pane or None)
        else:
            completion = adapter.probe_turn_completion(sid)
        error_settled = False
        cold_start_exempt = False
        if not completion.done and not getattr(completion, "unknown", False):
            # 若协调器选项 A 已将死锁旧轮次收口为本体 error 且其后无新轮次写入，
            # 允许在「重命名保全旧现场并新起 --resume 继承会话」后凭真实空闲窗格放行；
            # 若仍卡在旧死锁窗格上（无 ready 提示符或仍忙碌），绝不放行。
            error_settled = _is_ontology_error_settled(session, sid)
            if not error_settled and allow_cold_start_exemption and not getattr(session, "adopted", False):
                is_fresh_fn = getattr(session, "is_cold_start_pending_first_turn", None)
                if callable(is_fresh_fn) and bool(is_fresh_fn()):
                    cold_start_exempt = True
            if not error_settled and not cold_start_exempt:
                return False

        if not completion.done:
            if not pane.strip():
                return False
            ready_matcher = getattr(driver, "ready_signal", None)
            if ready_matcher is not None and not ready_matcher.matches(pane):
                return False
            if error_settled or cold_start_exempt:
                is_busy_fn = getattr(driver, "is_busy", None)
                if callable(is_busy_fn) and is_busy_fn(pane):
                    return False
                if family not in ("codex", "coreagent"):
                    idle_verdict = adapter.probe_harness_idle(sid, pane)
                    return bool(
                        not getattr(idle_verdict, "is_busy", False)
                        and idle_verdict.is_terminal_idle
                        and not idle_verdict.has_running_subshells
                    )
                return True

            # 转录无法判定轮次完成态（unknown=True，如文件未包含 USER_INPUT）时，
            # 仅对「已有非空转录落盘」且「实抓到非空终端就绪画面」的会话退回读屏信号；
            # 新建刚启动尚未落盘或无屏幕快照的会话一律保持 False 不放行。
            transcript = adapter.locate_transcript(sid)
            if transcript is None or not transcript.is_file():
                return False
            try:
                if transcript.stat().st_size <= 0:
                    return False
            except OSError:
                return False

        if not callable(capture) and completion.done:
            return True

        idle_verdict = adapter.probe_harness_idle(sid, pane)
        return bool(
            not getattr(idle_verdict, "is_busy", False)
            and idle_verdict.is_terminal_idle
            and not idle_verdict.has_running_subshells
        )
    except Exception:  # noqa: BLE001 — 读盘/读库/读屏失败只是这一轮判不出空闲
        return False


# ── UI runner 单例 ──────────────────────────────────────────────────
# server 进程内常驻一份，跨请求复用同一个会话池。路由层与空闲巡检 MUST 取同一个
# 实例：各取各的等于两个池，巡检回收的不是页面正在用的那些会话。
_ui_runner: UiSessionRunner | None = None


def get_runner() -> UiSessionRunner:
    """取 UI 专用 runner 单例（懒加载）。"""
    global _ui_runner
    if _ui_runner is None:
        _ui_runner = UiSessionRunner()
    return _ui_runner
