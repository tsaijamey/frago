"""PA 多内核常驻执行后端 —— 统一承接 WarmSessionPool（tmux CLI）与 CoreAgent。

Phase 3（spec 20260623-pa-tmux-resident-activation）：PA 本体不再每轮冷启动子进程，
而是按 session_key（=conv_key，无 conv_key 时用固定 ``__fallback__``）维持常驻会话。
G3（20261129-feishu-channel-base-plan）：解除对 ``claude`` 与 ``$HOME`` 的硬编码，
支持按绑定路由动态切换 ``claude`` / ``codex`` / ``opencode`` / ``agy`` / ``coreagent``、
透传 ``cwd`` / ``env`` / ``model`` / ``profile_id``，并在绑定指纹变更时自动驱逐旧会话重建。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from frago.agent_driver.pool import WarmSessionPool
from frago.agent_driver.tmux_session import TurnResult

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from frago.agent_driver.tmux_session import TmuxAgentSession


def _accepts_kwarg(fn: Any, name: str) -> bool:
    """检查目标方法是否接收指定关键字参数（兼容测试 FakePool 签名）。"""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.name == name or p.kind == inspect.Parameter.VAR_KEYWORD
        for p in params
    )


class PaTmuxRunner:
    """把 PA 一轮 send→answer 跑进常驻会话（tmux CLI 或 CoreAgent）的统一执行器。"""

    FALLBACK_KEY = "__fallback__"

    def __init__(
        self,
        *,
        pool: WarmSessionPool | None = None,
        cwd: str | None = None,
        agent_type: str | None = None,
    ) -> None:
        if pool is None:
            pool = WarmSessionPool()
        self._pool = pool
        self._cwd = cwd or str(Path.home())
        self._agent_type = agent_type
        self._session_fingerprints: dict[str, str] = {}
        self._session_meta: dict[str, dict[str, Any]] = {}
        self._coreagent_keys: set[str] = set()

    def _default_kernel(self, agent_type: str | None) -> str:
        from frago.init.agent_core import role_kernel_decision
        from frago.ontology.runtime import ROLE_MAIN, is_kernel_disabled

        cand = (agent_type or self._agent_type or "").strip()
        if cand and not is_kernel_disabled(cand):
            return cand
        return role_kernel_decision(ROLE_MAIN).resolved_kernel

    def _key(self, session_key: str | None) -> str:
        return session_key or self.FALLBACK_KEY

    def session(self, session_key: str | None) -> TmuxAgentSession | None:
        """取该 key 当前常驻的 tmux 会话对象（真空闲判定 / 喂料门用）。无则 None。"""
        return self._pool.peek(self._key(session_key))

    def session_meta(self, session_key: str | None) -> dict[str, Any] | None:
        """返回该 key 最近一次路由/启动元数据。"""
        return self._session_meta.get(self._key(session_key))

    def active_session_keys(self) -> list[str]:
        """当前常驻的全部 session_key（包含 tmux 会话与 coreagent 常驻会话）。"""
        keys = list(self._pool.active_ids())
        seen = set(keys)
        if self._coreagent_keys:
            from frago.server.services import coreagent_runner
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            for key in list(self._coreagent_keys):
                core_sid = (self._session_meta.get(key) or {}).get(
                    "core_sid"
                ) or core_session_id_for_conv(key)
                if coreagent_runner.running(core_sid) and key not in seen:
                    keys.append(key)
                    seen.add(key)
        return keys

    def _call_pool_run(
        self,
        prompt: str,
        *,
        agent_type: str,
        session_id: str,
        cwd: str,
        conv_key: str | None,
        timeout_s: float | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
    ) -> TurnResult:
        kwargs: dict[str, Any] = {
            "agent_type": agent_type,
            "session_id": session_id,
            "cwd": cwd,
            "conv_key": conv_key,
        }
        if timeout_s is not None:
            kwargs["timeout_s"] = timeout_s
        if env and _accepts_kwarg(self._pool.run, "env"):
            kwargs["env"] = dict(env)
        if model is not None and _accepts_kwarg(self._pool.run, "model"):
            kwargs["model"] = model
        return self._pool.run(prompt, **kwargs)

    def _call_pool_acquire(
        self,
        agent_type: str,
        session_id: str,
        cwd: str,
        *,
        conv_key: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {"conv_key": conv_key}
        if env and _accepts_kwarg(self._pool.acquire, "env"):
            kwargs["env"] = dict(env)
        if model is not None and _accepts_kwarg(self._pool.acquire, "model"):
            kwargs["model"] = model
        return self._pool.acquire(agent_type, session_id, cwd, **kwargs)

    def _inject_bootstrap(
        self,
        key: str,
        session_key: str | None,
        bootstrap: str,
        *,
        agent_type: str,
        cwd: str,
        env: dict[str, str] | None = None,
        model: str | None = None,
    ) -> None:
        """把 bootstrap 作为**独立一轮**注入并等它答完（``run`` / ``warm`` 唯一入口）。"""
        self._call_pool_run(
            bootstrap,
            agent_type=agent_type,
            session_id=key,
            cwd=cwd,
            conv_key=session_key,
            env=env,
            model=model,
        )

    def _run_coreagent(
        self,
        key: str,
        prompt: str,
        *,
        cwd: str,
        bootstrap: str | None = None,
        timeout_s: float | None = None,
        on_ready: Callable[[str], None] | None = None,
        env: dict[str, str] | None = None,
        profile_id: str | None = None,
    ) -> TurnResult:
        from frago.server.services import coreagent_runner
        from frago.server.services.routing.channel_route_resolver import (
            core_session_id_for_conv,
        )

        core_sid = core_session_id_for_conv(key)
        self._session_meta.setdefault(key, {})["core_sid"] = core_sid
        wait_s = float(timeout_s) if timeout_s is not None else coreagent_runner.WAIT_S
        is_new = key not in self._coreagent_keys and not coreagent_runner.running(core_sid)

        if bootstrap and is_new:
            coreagent_runner.send(
                core_sid,
                bootstrap,
                cwd=cwd,
                profile_id=profile_id or None,
                extra_env=env,
                wait_s=wait_s,
            )

        self._coreagent_keys.add(key)
        if on_ready is not None:
            on_ready(key)

        act = coreagent_runner.send(
            core_sid,
            prompt,
            cwd=cwd,
            profile_id=profile_id or None,
            extra_env=env,
            wait_s=wait_s,
        )
        return TurnResult(
            text=act.text or "",
            raw_delta="",
            status="ok",
            duration_ms=0,
        )

    def run(
        self,
        session_key: str | None,
        prompt: str,
        *,
        bootstrap: str | None = None,
        timeout_s: float | None = None,
        on_ready: Callable[[str], None] | None = None,
        agent_type: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        profile_id: str | None = None,
        employee_id: str | None = None,
        binding_fingerprint: str | None = None,
    ) -> TurnResult:
        """取/建该 key 的常驻会话，投喂一轮，返回完整 ``TurnResult``。"""
        key = self._key(session_key)
        eff_kernel = self._default_kernel(agent_type)
        eff_cwd = cwd or self._cwd

        if binding_fingerprint is not None:
            prev_fp = self._session_fingerprints.get(key)
            if prev_fp is not None and prev_fp != binding_fingerprint:
                self.evict(session_key)
            self._session_fingerprints[key] = binding_fingerprint

        self._session_meta[key] = {
            "agent_kernel": eff_kernel,
            "cwd": eff_cwd,
            "profile_id": profile_id or "",
            "employee_id": employee_id,
        }

        if eff_kernel == "coreagent":
            res = self._run_coreagent(
                key,
                prompt,
                cwd=eff_cwd,
                bootstrap=bootstrap,
                timeout_s=timeout_s,
                on_ready=on_ready,
                env=env,
                profile_id=profile_id,
            )
            self._register_channel_session(
                key, agent_kernel=eff_kernel, cwd=eff_cwd, employee_id=employee_id
            )
            return res

        if bootstrap and not self._pool.has(key):
            self._inject_bootstrap(
                key,
                session_key,
                bootstrap,
                agent_type=eff_kernel,
                cwd=eff_cwd,
                env=env,
                model=model,
            )

        if on_ready is not None:
            on_ready(key)

        res = self._call_pool_run(
            prompt,
            agent_type=eff_kernel,
            session_id=key,
            cwd=eff_cwd,
            conv_key=session_key,
            timeout_s=timeout_s,
            env=env,
            model=model,
        )
        self._register_channel_session(
            key, agent_kernel=eff_kernel, cwd=eff_cwd, employee_id=employee_id
        )
        return res

    def warm(
        self,
        session_key: str | None,
        *,
        bootstrap: str | None = None,
        on_ready: Callable[[str], None] | None = None,
        agent_type: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        profile_id: str | None = None,
        employee_id: str | None = None,
        binding_fingerprint: str | None = None,
    ) -> bool:
        """预热该 key 的常驻会话（重启后预热用）。已活则直接复用、不重建，返回 ``False``。"""
        key = self._key(session_key)
        eff_kernel = self._default_kernel(agent_type)
        eff_cwd = cwd or self._cwd

        if binding_fingerprint is not None:
            prev_fp = self._session_fingerprints.get(key)
            if prev_fp is not None and prev_fp != binding_fingerprint:
                self.evict(session_key)
            self._session_fingerprints[key] = binding_fingerprint

        self._session_meta[key] = {
            "agent_kernel": eff_kernel,
            "cwd": eff_cwd,
            "profile_id": profile_id or "",
            "employee_id": employee_id,
        }

        if eff_kernel == "coreagent":
            from frago.server.services import coreagent_runner
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            core_sid = core_session_id_for_conv(key)
            self._session_meta[key]["core_sid"] = core_sid
            if coreagent_runner.running(core_sid):
                self._coreagent_keys.add(key)
                return False
            if bootstrap is not None:
                coreagent_runner.send(
                    core_sid,
                    bootstrap,
                    cwd=eff_cwd,
                    profile_id=profile_id or None,
                    extra_env=env,
                )
            self._coreagent_keys.add(key)
            if on_ready is not None:
                on_ready(key)
            self._register_channel_session(
                key, agent_kernel=eff_kernel, cwd=eff_cwd, employee_id=employee_id
            )
            return True

        if self._pool.has(key):
            session = self._pool.peek(key)
            if session is not None and session.is_alive():
                return False
        if bootstrap is not None:
            self._inject_bootstrap(
                key,
                session_key,
                bootstrap,
                agent_type=eff_kernel,
                cwd=eff_cwd,
                env=env,
                model=model,
            )
            if on_ready is not None:
                on_ready(key)
        else:
            self._call_pool_acquire(
                eff_kernel,
                key,
                eff_cwd,
                conv_key=session_key,
                env=env,
                model=model,
            )
        self._register_channel_session(
            key, agent_kernel=eff_kernel, cwd=eff_cwd, employee_id=employee_id
        )
        return True

    @staticmethod
    def _register_channel_session(
        conv_key: str,
        *,
        agent_kernel: str,
        cwd: str,
        employee_id: str | None,
    ) -> str | None:
        """将外部渠道（如飞书）常驻会话登记到本体存储，明确标为 origin='channel' 与归属员工，防止被误归为 worker。"""
        try:
            from frago.server.services.routing.channel_route_resolver import (
                session_id_for_conv_kernel,
            )
            from frago.session.service import SessionOntologyService

            native_sid = str(session_id_for_conv_kernel(conv_key, agent_kernel) or "").strip()
            if not native_sid or (
                agent_kernel in ("agy", "codex", "opencode") and native_sid == conv_key
            ):
                return None

            svc = SessionOntologyService()
            existing = svc.store.get(native_sid)
            clean_emp = (employee_id or "").strip() or None
            if existing is None:
                svc.launch_agent_session(
                    session_id=native_sid,
                    agent_kernel=agent_kernel,
                    origin="channel",
                    is_worker=False,
                    cwd=cwd,
                    employee_id=clean_emp,
                    extra={"conv_key": conv_key},
                )
            else:
                changed = False
                if existing.origin != "channel":
                    existing.origin = "channel"
                    changed = True
                if existing.is_worker:
                    existing.is_worker = False
                    changed = True
                if clean_emp and existing.employee_id != clean_emp:
                    existing.employee_id = clean_emp
                    changed = True
                if changed:
                    svc.store.save(existing)
            return native_sid
        except Exception:
            logger.debug("Failed to register channel session for conv=%s", conv_key, exc_info=True)
            return None

    def compact(self, session_key: str | None) -> bool:
        """向该 key 的常驻会话就地发 ``/compact`` slash 命令并提交（仅 tmux 会话适用）。"""
        from frago.agent_driver.pane_lock import pane_write_lock

        key = self._key(session_key)
        if key in self._coreagent_keys:
            return False
        session = self._pool.peek(key)
        if session is None:
            return False
        with pane_write_lock(tmux_name=getattr(session, "tmux_name", None), session_id=key):
            session.send_text("/compact")
            session.send_keys("Enter")
        return True

    def evict(self, session_key: str | None) -> bool:
        """驱逐该 key 的常驻会话（rotation 或绑定变更用）。返回是否命中。"""
        key = self._key(session_key)
        hit = self._pool.evict(key)
        meta = self._session_meta.pop(key, None)
        self._session_fingerprints.pop(key, None)
        was_core = key in self._coreagent_keys or (meta or {}).get("agent_kernel") == "coreagent"
        self._coreagent_keys.discard(key)
        if was_core:
            from frago.server.services import coreagent_runner
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            core_sid = (meta or {}).get("core_sid") or core_session_id_for_conv(key)
            if coreagent_runner.evict_session(core_sid):
                hit = True
        return hit

    def shutdown(self) -> None:
        """关闭全部常驻会话（server 停机用）。"""
        for key in list(self._coreagent_keys):
            from frago.server.services import coreagent_runner
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            core_sid = (self._session_meta.get(key) or {}).get(
                "core_sid"
            ) or core_session_id_for_conv(key)
            coreagent_runner.evict_session(core_sid)
        self._coreagent_keys.clear()
        self._session_meta.clear()
        self._session_fingerprints.clear()
        self._pool.shutdown()
