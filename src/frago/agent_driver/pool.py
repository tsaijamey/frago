"""WarmSessionPool —— 常驻 tmux 会话池，兑现延迟收益。

冷启动只在每个会话一生付一次：同一 session_id 的后续消息直接送进活着的 TUI。
职责：按 session_id 保活与复用、LRU 驱逐、探测崩溃后重建。resume 恢复（把跨重启
的历史重新注入）由调用方在重建回调里提供，pool 只负责"何时该重建"。

**贯穿全模块的一条：活着的会话不杀。** 人在页面上发一句话，等的是这句话进到那场会话
里；每一次多余的 kill + resume 都是十几秒的白等，会话要是正干着活，那一轮的工具调用与
后台 worker 还会一起丢——而界面上看不出发生过这件事，人只觉得"它怎么从头开始了"。
三个杀点因此各有各的闸：

- **抢名**（内存池不认识、但同名 tmux 还在，服务重启后就是这个状态）：先问里面那个
  agent 还活着没有。活着就**接管**，一秒不花；只剩 shell 壳才清掉重建。
- **数量上限**：跳过正在干活的，也跳过调用方刚要到手的那一场；全都动不得时宁可暂时
  超编，等空闲巡检去收。
- **空闲巡检**（``evict_idle``）：判据本来就只认"最新一轮确已终结"，仍在干活的一律
  返回"判不出"、绝不回收。这一条一直是对的。
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Literal

from frago.agent_driver.driver import load_driver
from frago.agent_driver.tmux_session import (
    TmuxAgentSession,
    TmuxRunner,
    TurnResult,
    _ColdStartFallbackRequested,
)

logger = logging.getLogger(__name__)

# 会话重建时的可选回调：拿到刚开好的会话，注入跨重启需要恢复的历史/上下文。
ResumeHook = Callable[[TmuxAgentSession], None]


class WarmSessionPool:
    """保活一组常驻会话，按 session_id 复用。"""

    def __init__(
        self,
        *,
        max_size: int = 8,
        runner: TmuxRunner | None = None,
        clock: Callable[[], float] = time.monotonic,
        default_env: dict[str, str] | None = None,
        reconcile_idle: Callable[[TmuxAgentSession], bool] | None = None,
        async_evict: bool | None = None,
        protect_grace_s: float = 60.0,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        self._max_size = max_size
        self._runner = runner
        self._clock = clock
        self._default_env = dict(default_env) if default_env else {}
        self._reconcile_idle = reconcile_idle
        # 只要挂载了耗时的权威空闲探针或运行在真实 tmux 环境下，默认把容量驱逐迁出
        # acquire() 的 open()->submit() 关键路径改为后台单飞异步驱逐，杜绝新会话被全池探测拖死。
        # 无 reconcile_idle 且注入 fake runner 的纯内存单测保持同步驱逐行为。
        self._async_evict = (
            (reconcile_idle is not None or runner is None)
            if async_evict is None
            else bool(async_evict)
        )
        self._protect_grace_s = max(0.0, float(protect_grace_s))
        self._lock = threading.RLock()
        # per-key 单飞初始化锁：同一规范 session_id 并发冷启动/接管严格串行，
        # 不同会话键各自持有独立锁，冷启动完全并行互不阻塞。
        self._inflight_locks: dict[str, threading.RLock] = {}
        self._inflight_waiters: dict[str, int] = {}
        # OrderedDict 充当 LRU：末尾为最近使用。
        self._sessions: OrderedDict[str, TmuxAgentSession] = OrderedDict()
        # 别名 → 池里的真实键。见 ``alias``。
        self._aliases: dict[str, str] = {}
        # 刚进入池中、尚未完成首轮 submit() 的新会话/活跃会话保护截止时间（单调时钟秒）。
        self._protected_until: dict[str, float] = {}
        # 后台异步驱逐单飞状态。
        self._evict_running: bool = False
        self._evict_pending: bool = False
        self._evict_idle_event = threading.Event()
        self._evict_idle_event.set()
        self._shutdown_requested: bool = False

    # ── 查询 ────────────────────────────────────────────────────────
    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    def _key(self, session_id: str) -> str:
        """把可能是别名的编号翻成池里的真实键。不是别名就原样返回。"""
        with self._lock:
            return self._aliases.get(session_id, session_id)

    def alias(self, alias_id: str, session_id: str) -> bool:
        """让 ``alias_id`` 也指向池里 ``session_id`` 那一场。命中返回 True。

        给"编号是事后认领来的"那两家用（codex / opencode）：新建会话时 frago 只有
        自己 mint 的一个把手，agent 起来之后才分配真正的会话编号。这两个名字指的是
        **同一个 TUI**，池里 MUST 只有一份。

        不这样做的后果很具体：页面认到编号后紧接着再发一句话，池里查不到那个编号，
        于是又起一个 tmux 去 ``codex resume <同一个编号>``。codex 0.149 给每场会话上了
        单写者锁，第二次 resume 会在 TUI bootstrap 阶段直接失败退出（20260902 实测），
        这一轮就此报废——而失败屏上启动横幅还在，读屏差一点就把它当成一场活会话。

        别名**只登记不新建**：目标不在池里就什么都不做、返回 False。凭空造一条指向
        空处的别名，只会让下一次 acquire 拿着一个不存在的键去起会话。

        会话对象自己的 ``session_id`` 一个字都不改：driver 侧的认领映射
        （codex/opencode 的 binding）正是拿它当键，改了等于让 driver 重认一遍，
        两场会话的记录就此互串。
        """
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or alias_id == session_id:
                return False
            self._aliases[alias_id] = session_id
        session.rename_tmux(alias_id)
        return True

    def has(self, session_id: str) -> bool:
        with self._lock:
            return self._aliases.get(session_id, session_id) in self._sessions

    def peek(self, session_id: str) -> TmuxAgentSession | None:
        """取一个已常驻的会话对象（不触发重建 / 不刷新 LRU）。无则 None。"""
        with self._lock:
            return self._sessions.get(self._aliases.get(session_id, session_id))

    def active_ids(self) -> list[str]:
        with self._lock:
            aliases = [
                alias_id
                for alias_id, target in self._aliases.items()
                if target in self._sessions
            ]
            return list(dict.fromkeys([*self._sessions.keys(), *aliases]))

    def aliases_for(self, session_id: str) -> list[str]:
        """返回指向 ``session_id`` 所属同一池项的全部别名编号（例如认领后的真实会话 ID）。"""
        with self._lock:
            key = self._aliases.get(session_id, session_id)
            return [alias_id for alias_id, target in self._aliases.items() if target == key]

    def drain_eviction(self, timeout_s: float = 5.0) -> bool:
        """等待在途后台异步驱逐收尾（供测试或有序关闭使用）。"""
        return self._evict_idle_event.wait(timeout=timeout_s)

    @contextlib.contextmanager
    def _single_flight(self, key: str) -> Iterator[None]:
        """按规范键获取单飞锁，确保同一会话冷启动/接管不并发撞名，不同会话互不阻塞。"""
        with self._lock:
            slot_lock = self._inflight_locks.get(key)
            if slot_lock is None:
                slot_lock = threading.RLock()
                self._inflight_locks[key] = slot_lock
            self._inflight_waiters[key] = self._inflight_waiters.get(key, 0) + 1
        slot_lock.acquire()
        try:
            yield
        finally:
            slot_lock.release()
            with self._lock:
                rem = self._inflight_waiters.get(key, 1) - 1
                if rem <= 0:
                    self._inflight_waiters.pop(key, None)
                    if self._inflight_locks.get(key) is slot_lock:
                        self._inflight_locks.pop(key, None)
                else:
                    self._inflight_waiters[key] = rem

    # ── 核心：取一个活会话（复用 / 重建 / 新建） ──────────────────────
    def acquire(
        self,
        agent_type: str,
        session_id: str,
        cwd: str,
        *,
        native_session_id: bool = False,
        conv_key: str | None = None,
        resume_hook: ResumeHook | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        origin: Literal["human", "worker"] | None = None,
        require_existing_session: bool = False,
    ) -> TmuxAgentSession:
        session, _ = self._acquire_internal(
            agent_type,
            session_id,
            cwd,
            native_session_id=native_session_id,
            conv_key=conv_key,
            resume_hook=resume_hook,
            env=env,
            model=model,
            origin=origin,
            require_existing_session=require_existing_session,
            initial_prompt=None,
            on_stage=None,
        )
        return session

    def _acquire_internal(
        self,
        agent_type: str,
        session_id: str,
        cwd: str,
        *,
        native_session_id: bool = False,
        conv_key: str | None = None,
        resume_hook: ResumeHook | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        origin: Literal["human", "worker"] | None = None,
        require_existing_session: bool = False,
        initial_prompt: str | None = None,
        on_stage: Callable[[str], None] | None = None,
    ) -> tuple[TmuxAgentSession, tuple[str | None, str] | None]:
        """取活会话，或对符合本体契约的冷启动执行「带首句直传拉起 + 三条件单次静默回退」。

        返回值二元组 ``(session, cold_start_turn_anchor)``：
        - ``cold_start_turn_anchor`` 非 None 时表示首句已通过冷启动直传确认落地，调用方直接
          进入完成轮询（不再重复 ``session.send``）；
        - ``cold_start_turn_anchor`` 为 None 时表示复用热会话、接管孤儿会话，或走三段式
          ``open()``（含命中三条件静默回退后自动降级至 ``open()``）。
        """
        flight_key = self._key(session_id)
        with self._single_flight(flight_key):
            with self._lock:
                canonical_key = self._aliases.get(session_id, session_id)
                existing = self._sessions.get(canonical_key)
            if existing is not None:
                if existing.is_alive() and existing.has_live_agent() is not False:
                    if origin is not None and existing.origin is None:
                        existing.origin = origin
                    with self._lock:
                        if self._sessions.get(canonical_key) is existing:
                            self._sessions.move_to_end(canonical_key)
                            if self._protect_grace_s > 0:
                                self._protected_until[canonical_key] = (
                                    self._clock() + self._protect_grace_s
                                )
                    return existing, None
                with self._lock:
                    if self._sessions.get(canonical_key) is existing:
                        del self._sessions[canonical_key]
                        self._protected_until.pop(canonical_key, None)

            driver = load_driver(agent_type)
            merged_env = dict(self._default_env)
            if env:
                merged_env.update(env)
            session = TmuxAgentSession(
                session_id=canonical_key,
                driver=driver,
                cwd=cwd,
                native_session_id=native_session_id,
                conv_key=conv_key,
                runner=self._runner,
                env=merged_env or None,
                model=model,
                origin=origin,
            )
            bound_id = session.bound_native_session_id()
            if bound_id and bound_id != canonical_key:
                with self._lock:
                    bound_key = self._aliases.get(bound_id, bound_id)
                    bound_existing = self._sessions.get(bound_key)
                if (
                    bound_existing is not None
                    and bound_existing.is_alive()
                    and bound_existing.has_live_agent() is not False
                ):
                    with self._lock:
                        if self._sessions.get(bound_key) is bound_existing:
                            self._aliases[canonical_key] = bound_key
                            self._sessions.move_to_end(bound_key)
                            if self._protect_grace_s > 0:
                                self._protected_until[bound_key] = (
                                    self._clock() + self._protect_grace_s
                                )
                    return bound_existing, None

            if session.is_alive():
                if session.has_live_agent() is True:
                    self._adopt(session)
                    return self._insert_and_trigger_evict(session, canonical_key), None
                self._safe_close(session)

            # 仅对非借住、已停冷启动且携带首句、且驱动本体声明 cold_start_prompt_delivery == native
            # 启用冷启动直传；若命中三条件静默回退闸门，单次降级至三段式 open() + send()。
            if (
                resume_hook is None
                and initial_prompt is not None
                and session.can_use_cold_start_delivery(
                    initial_prompt,
                    require_existing_session=require_existing_session,
                )
            ):
                try:
                    anchor = session.open_with_initial_prompt(
                        initial_prompt,
                        require_existing_session=require_existing_session,
                        on_launched=(
                            (lambda: on_stage("claiming")) if on_stage is not None else None
                        ),
                    )
                    registered = self._insert_and_trigger_evict(session, canonical_key)
                    return registered, anchor
                except _ColdStartFallbackRequested:
                    logger.info(
                        "cold-start prompt delivery silently downgraded to 3-stage fallback "
                        "(agent=%s, session=%s)",
                        agent_type,
                        canonical_key,
                    )

            if require_existing_session:
                session.open(require_existing_session=True)
            else:
                session.open()
            if resume_hook is not None:
                resume_hook(session)
            return self._insert_and_trigger_evict(session, canonical_key), None

    def _insert_and_trigger_evict(
        self, session: TmuxAgentSession, session_id: str
    ) -> TmuxAgentSession:
        """将刚就绪/接管的会话登记进池并触发超容驱逐（异步模式下绝不阻塞 open->submit 关键路径）。"""
        bound_id = session.bound_native_session_id()
        duplicate_to_close: TmuxAgentSession | None = None
        winner = session
        with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None and existing is not session:
                # 极端并发别名竞态下不覆写先入槽的活句柄，保留先入槽者并关闭多余副本
                winner = existing
                duplicate_to_close = session
            else:
                self._sessions[session_id] = session
                if bound_id and bound_id != session_id:
                    self._aliases[bound_id] = session_id
                self._sessions.move_to_end(session_id)
                if self._protect_grace_s > 0:
                    self._protected_until[session_id] = self._clock() + self._protect_grace_s
            over_capacity = len(self._sessions) > self._max_size
        if duplicate_to_close is not None:
            self._safe_close(duplicate_to_close)
            return winner
        if not over_capacity:
            return winner
        if self._async_evict:
            self._schedule_async_evict()
        else:
            self._evict_if_needed(protect=session_id)
        return winner

    def _register_bound_alias(self, session: TmuxAgentSession, session_id: str) -> None:
        """若会话已绑定真实原生编号，补齐热池别名映射，使按真编号与业务键均可命中同一句柄。"""
        bound_id = session.bound_native_session_id()
        if bound_id and bound_id != session_id:
            with self._lock:
                self._aliases[bound_id] = session_id

    def acquire_or_cold_start_submit(
        self,
        agent_type: str,
        session_id: str,
        cwd: str,
        prompt: str,
        *,
        native_session_id: bool = False,
        conv_key: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        origin: Literal["human", "worker"] | None = None,
        require_existing_session: bool = False,
    ) -> tuple[TmuxAgentSession, bool]:
        """给 ``submit_when_idle`` 使用：冷启动且具备 native 能力时直接带首句启动并确认落地。

        返回 ``(session, already_landed)``：
        - ``already_landed=True`` 表示冷启动首句已通过有界确认窗确认写入原生转录，无需再次敲字；
        - ``already_landed=False`` 表示复用了热会话或已降级为三段式 ``open()``，需由调用方按热会话投喂。
        """
        session, cold_anchor = self._acquire_internal(
            agent_type,
            session_id,
            cwd,
            native_session_id=native_session_id,
            conv_key=conv_key,
            env=env,
            model=model,
            origin=origin,
            require_existing_session=require_existing_session,
            initial_prompt=prompt,
            on_stage=None,
        )
        return session, (cold_anchor is not None)

    def run(
        self,
        prompt: str,
        *,
        agent_type: str,
        session_id: str,
        cwd: str,
        native_session_id: bool = False,
        conv_key: str | None = None,
        timeout_s: float | None = None,
        resume_hook: ResumeHook | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        origin: Literal["human", "worker"] | None = None,
        on_stage: Callable[[str], None] | None = None,
        on_submitted: Callable[[], None] | None = None,
        require_existing_session: bool = False,
    ) -> TurnResult:
        """取活会话 → 投喂一轮；会话保活留待复用。

        ``timeout_s`` 缺省 None = 这一轮不设时间上限（见 ``TmuxAgentSession.send``）；
        调用方要墙钟上限就自己传一个正数。
        ``on_submitted`` 在消息投喂并确认落盘后立即回调，供调用方秒级释放注入排他锁，
        严禁横跨整轮同步等待持续持锁。
        """
        if on_stage is not None:
            with contextlib.suppress(Exception):
                on_stage("launching")
        acquire_overridden = (
            "acquire" in self.__dict__ or type(self).acquire is not WarmSessionPool.acquire
        )
        if acquire_overridden:
            session = self.acquire(
                agent_type,
                session_id,
                cwd,
                native_session_id=native_session_id,
                conv_key=conv_key,
                resume_hook=resume_hook,
                env=env,
                model=model,
                origin=origin,
            )
            cold_anchor = None
        else:
            session, cold_anchor = self._acquire_internal(
                agent_type,
                session_id,
                cwd,
                native_session_id=native_session_id,
                conv_key=conv_key,
                resume_hook=resume_hook,
                env=env,
                model=model,
                origin=origin,
                require_existing_session=require_existing_session,
                initial_prompt=prompt,
                on_stage=on_stage,
            )
        if cold_anchor is not None:
            if on_submitted is not None:
                with contextlib.suppress(Exception):
                    on_submitted()
            baseline_marker, pre_snapshot = cold_anchor
            return session.await_cold_start_turn(
                prompt,
                baseline_marker=baseline_marker,
                pre_snapshot=pre_snapshot,
                timeout_s=timeout_s,
            )
        if on_stage is not None or on_submitted is not None:
            if on_stage is not None:
                with contextlib.suppress(Exception):
                    on_stage("submitting")
            submitted_fired = False

            def _notify_submitted() -> None:
                nonlocal submitted_fired
                if submitted_fired:
                    return
                submitted_fired = True
                if on_stage is not None:
                    with contextlib.suppress(Exception):
                        on_stage("claiming")
                if on_submitted is not None:
                    with contextlib.suppress(Exception):
                        on_submitted()

            supports_on_submitted = False
            with contextlib.suppress(TypeError, ValueError):
                sig = inspect.signature(session.send)
                supports_on_submitted = "on_submitted" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
            if supports_on_submitted:
                return session.send(
                    prompt,
                    timeout_s=timeout_s,
                    on_submitted=_notify_submitted,
                )
            result = session.send(prompt, timeout_s=timeout_s)
            _notify_submitted()
            return result
        return session.send(prompt, timeout_s=timeout_s)

    # ── 生命周期 ─────────────────────────────────────────────────────
    def evict(self, session_id: str) -> bool:
        """主动驱逐一个会话（kill tmux）。返回是否命中。

        指向它的别名一并清掉：留着的话，下一次 acquire 会拿这条别名去查一个已经不在
        池里的键，落到"翻不出来 → 原样当新会话"的路上，行为与没有别名时一致，但排查
        时会看见一张对不上号的映射表。
        """
        with self._lock:
            key = self._aliases.get(session_id, session_id)
            session = self._sessions.pop(key, None)
            if session is None:
                return False
            self._drop_aliases(key)
            self._protected_until.pop(key, None)
        self._safe_close(session)
        return True

    def detach(self, session_id: str) -> TmuxAgentSession | None:
        """从热池槽位摘除会话句柄及别名，但**绝不**调用 ``close()`` / ``kill-session``。

        用于选项 A 卡死现场保全：旧 tmux 已重命名为取证名（如 ``frago-wedged-...``），
        将旧句柄从内存热池摘除后，后续 ``acquire()`` 将沿 ``--resume`` 路径新建继承会话，
        同时完整保留旧 tmux 现场供人工排查。返回被摘除的句柄（未命中返回 None）。
        """
        with self._lock:
            key = self._aliases.get(session_id, session_id)
            session = self._sessions.pop(key, None)
            if session is None:
                return None
            self._drop_aliases(key)
            self._protected_until.pop(key, None)
        return session

    def _drop_aliases(self, session_id: str) -> None:
        with self._lock:
            for alias_id in [a for a, target in self._aliases.items() if target == session_id]:
                del self._aliases[alias_id]

    def evict_idle(
        self,
        idle_age_fn: Callable[[TmuxAgentSession], float | None],
        timeout_s: float,
    ) -> list[str]:
        """按空闲时长驱逐会话——叠加在数量 LRU 之上的时间维度回收。

        ``idle_age_fn(session)`` 返回该会话「自上次实质停顿以来的秒数」；返回 None
        表示无法判定空闲（仍在干活 / 无锚点），这类会话 NEVER 被回收。空闲秒数
        严格大于 ``timeout_s`` 才驱逐。返回被驱逐的 session_id 列表。
        """
        evicted: list[str] = []
        # 先快照再驱逐，避免在迭代中改字典。
        with self._lock:
            snapshot = list(self._sessions.items())
        for session_id, session in snapshot:
            age = idle_age_fn(session)
            if age is not None and age > timeout_s and self.evict(session_id):
                evicted.append(session_id)
        return evicted

    def shutdown(self, *, detach_live_tmux: bool = False) -> None:
        """关闭全部会话；``detach_live_tmux=True`` 时仅脱管句柄不杀在活 tmux 会话。"""
        with self._lock:
            self._shutdown_requested = True
            self._evict_pending = False
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._aliases.clear()
            self._protected_until.clear()
        if detach_live_tmux:
            return
        for session in sessions:
            self._safe_close(session)

    # ── 内部 ────────────────────────────────────────────────────────
    @staticmethod
    def _adopt(session: TmuxAgentSession) -> None:
        """接管一个还活着的孤儿会话：标活，并把输入框里的残留清掉。

        **清残留是接管的必要条件，不是顺手做的。** 这个 TUI 不是本进程起的，输入框里
        可能躺着上一个人打了一半没发出去的话（本机实测就有：某场会话的框里留着一整句
        待发的指令）。不清就打字，用户那句话会被这段陌生的残留顶在前面送出去——他看到
        的是自己没写过的内容，而且完全无从解释。

        清不干净不阻断接管：driver 没提供清空动作、或者清了确认不了，最坏是这一轮带上
        残留，比起把一个健康会话杀掉重来仍然是小得多的代价；两种情况都留一条日志。
        """
        session.status = "idle"
        session.adopted = True
        consume_cold_start = getattr(session, "consume_cold_start_exemption", None)
        if callable(consume_cold_start):
            consume_cold_start()
        session.last_active_at = datetime.now(UTC)

        # 先看一眼窗格：
        # 1. 若会话正处于推理/工具调用忙态（例如刚执行完 8093 重启的活跃回合），严禁发清空键，
        #    标为 busy 后立刻无损接管返回；
        # 2. 若输入框本身已就绪为空，同样零按键直接返回；
        # 3. 仅在非忙态且输入框有残留草稿时执行 clear_input。
        try:
            pane_text = session.capture_pane()
        except Exception:
            pane_text = None
            logger.debug("could not read pane of %s before adopting", session.tmux_name)

        if pane_text is not None:
            is_busy_fn = getattr(session.driver, "is_busy", None)
            if callable(is_busy_fn):
                try:
                    if is_busy_fn(pane_text):
                        session.status = "busy"
                        return
                except Exception:
                    logger.debug(
                        "is_busy probe failed for %s during adopt",
                        session.tmux_name,
                        exc_info=True,
                    )
            try:
                if session.driver.ready_signal.matches(pane_text):
                    return
            except Exception:
                logger.debug(
                    "ready_signal probe failed for %s during adopt",
                    session.tmux_name,
                    exc_info=True,
                )

        clear = session.driver.clear_input
        if clear is None:
            logger.info(
                "adopted orphan tmux session %s; driver %s cannot clear the input box",
                session.tmux_name,
                session.driver.agent_type,
            )
            return
        try:
            if not clear(session):
                logger.warning(
                    "adopted orphan tmux session %s but could not confirm the input box "
                    "is empty; this turn may carry leftover text",
                    session.tmux_name,
                )
        except Exception:
            logger.warning(
                "adopted orphan tmux session %s; clearing the input box failed",
                session.tmux_name,
                exc_info=True,
            )

    def _is_protected_locked(self, sid: str, protect: str | None, now: float) -> bool:
        if sid == protect:
            return True
        until = self._protected_until.get(sid)
        if until is None:
            return False
        if now < until:
            return True
        self._protected_until.pop(sid, None)
        return False

    def _is_evictable(
        self, sid: str, session: TmuxAgentSession, protect: str | None
    ) -> bool:
        if sid == protect:
            return False
        if getattr(session, "_in_flight", False):
            return False
        if session.status not in ("busy", "timed_out"):
            return True
        if self._reconcile_idle is not None:
            with contextlib.suppress(Exception):
                return bool(self._reconcile_idle(session))
        return False

    def _schedule_async_evict(self) -> None:
        """后台单飞异步驱逐调度：同一时刻最多一条守护线程在探测与回收超容会话。"""
        with self._lock:
            if self._shutdown_requested:
                return
            if self._evict_running:
                self._evict_pending = True
                return
            self._evict_running = True
            self._evict_pending = False
            self._evict_idle_event.clear()
        thread = threading.Thread(
            target=self._run_async_evict,
            name="warm-pool-async-evict",
            daemon=True,
        )
        thread.start()

    def _run_async_evict(self) -> None:
        try:
            while True:
                self._evict_if_needed(protect=None, respect_protection_window=True)
                with self._lock:
                    if (
                        self._evict_pending
                        and not self._shutdown_requested
                        and len(self._sessions) > self._max_size
                    ):
                        self._evict_pending = False
                        continue
                    self._evict_running = False
                    self._evict_idle_event.set()
                    return
        except Exception:  # noqa: BLE001 — 后台驱逐异常绝不泄露为未捕获线程崩溃
            logger.debug("warm pool async eviction failed", exc_info=True)
            with self._lock:
                self._evict_running = False
                self._evict_idle_event.set()

    def _evict_if_needed(
        self,
        *,
        protect: str | None = None,
        respect_protection_window: bool = False,
    ) -> None:
        """超出数量上限时按最久未用回收，**两类会话一个都不动**。

        一是 ``protect`` 指的那一场（及异步驱逐时仍在保护窗口内的刚起新会话）——调用方刚要到手、
        正要往里投喂的那一场。不排除它，在"其余的全都在忙"时会选中它本人：刚起好的会话当场被
        自己挤掉，调用方拿着一个已经被 kill 的把手去投喂。

        二是**正在干活的**。从前这里只看"谁最久没被碰过"：一场跑了二十分钟的长任务，
        期间人在页面上点开并发话给另外若干场会话，它就会被挤掉——那一轮的工具调用、
        后台起的 worker，连同还没落盘的产出一起没，而界面上看不出发生过这件事。
        若提供了 ``reconcile_idle`` 权威探针回调，对超时滞留的 ``busy``/``timed_out``
        先核验真实空闲态，确认已完成并自愈回 ``idle`` 后才允许回收。

        耗时的空闲探测（``_reconcile_idle``）与关闭（``_safe_close``）均在锁外执行，
        避免阻塞并发 ``acquire()`` 进入 ``submit()``。
        """
        while True:
            now = self._clock()
            with self._lock:
                if self._shutdown_requested or len(self._sessions) <= self._max_size:
                    return
                candidates = [
                    (sid, sess)
                    for sid, sess in self._sessions.items()
                    if sid != protect
                    and not (
                        respect_protection_window and self._is_protected_locked(sid, protect, now)
                    )
                ]

            victim: tuple[str, TmuxAgentSession] | None = None
            for sid, sess in candidates:
                if self._is_evictable(sid, sess, protect):
                    victim = (sid, sess)
                    break

            if victim is None:
                with self._lock:
                    cur_len = len(self._sessions)
                logger.info(
                    "warm pool over capacity (%d > %d): every other session is busy or protected, "
                    "keeping them all until one finishes",
                    cur_len,
                    self._max_size,
                )
                return

            victim_sid, victim_sess = victim
            old_session: TmuxAgentSession | None = None
            recheck_now = self._clock()
            with self._lock:
                if self._shutdown_requested or len(self._sessions) <= self._max_size:
                    return
                live_sess = self._sessions.get(victim_sid)
                if (
                    live_sess is victim_sess
                    and victim_sid != protect
                    and not (
                        respect_protection_window
                        and self._is_protected_locked(victim_sid, protect, recheck_now)
                    )
                    and not getattr(live_sess, "_in_flight", False)
                    and (
                        live_sess.status not in ("busy", "timed_out")
                        or self._reconcile_idle is not None
                    )
                ):
                    old_session = self._sessions.pop(victim_sid)
                    self._drop_aliases(victim_sid)
                    self._protected_until.pop(victim_sid, None)
            if old_session is not None:
                self._safe_close(old_session)
            else:
                # 候选在探测期间已被复用或重新切忙，避免死循环，等待下次巡检
                return

    @staticmethod
    def _safe_close(session: TmuxAgentSession) -> None:
        with contextlib.suppress(Exception):
            session.close()
