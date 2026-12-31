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


def coalesce_cold_start_prompt(bootstrap: str, prompt: str) -> str:
    """把冷启动系统/员工语境与首条真实用户消息合拼为单次模型提交。

    严禁再把 bootstrap 拆成独立空跑轮，避免产生「大助理已就位」等内部就位语并消掉双倍延迟。
    """
    boot = (bootstrap or "").strip()
    user_msg = (prompt or "").strip()
    if not boot:
        return prompt
    if not user_msg:
        return boot
    return (
        f"{boot}\n\n"
        "---\n"
        "【本轮需要立即处理的用户消息】\n"
        "请直接完成并回复下面这条消息本身；严禁输出「已就位」「收到请发任务」等内部初始化确认语。\n\n"
        f"{user_msg}"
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
        # 逻辑 conv_key -> 当前活跃 slot_key（G1 等于 conv_key，G2+ 为 conv_key#g<N>）。
        self._conv_active_slots: dict[str, str] = {}
        # 冷启动合拼轮若在首轮提交前抛出 busy/瞬态异常，保留该标记以确保原位重试不丢 bootstrap。
        self._unsubmitted_bootstrap_keys: set[str] = set()

    def _default_kernel(self, agent_type: str | None) -> str:
        from frago.init.agent_core import role_kernel_decision
        from frago.ontology.runtime import ROLE_MAIN, is_kernel_disabled

        cand = (agent_type or self._agent_type or "").strip()
        if cand and not is_kernel_disabled(cand):
            return cand
        return role_kernel_decision(ROLE_MAIN).resolved_kernel

    def _key(self, session_key: str | None) -> str:
        return session_key or self.FALLBACK_KEY

    def active_slot_key(self, session_key: str | None) -> str:
        """返回逻辑 ``conv_key`` 当前绑定的池键/驱动键 ``slot_key``（兼容直接传入 ``slot_key``）。"""
        raw = self._key(session_key)
        if raw in self._session_meta or (hasattr(self._pool, "has") and self._pool.has(raw)) or raw in self._coreagent_keys:
            return raw
        mapped = self._conv_active_slots.get(raw)
        if mapped:
            return mapped
        try:
            from frago.server.services.routing.channel_route_resolver import (
                is_generation_slot_key,
                resolve_active_slot_for_conv,
            )

            if raw != self.FALLBACK_KEY and not is_generation_slot_key(raw):
                slot, _gen, _sid = resolve_active_slot_for_conv(raw)
                if slot:
                    return slot
        except Exception:  # noqa: BLE001
            pass
        return raw

    def _resolve_pool_key(self, session_key: str | None, slot_key: str | None) -> tuple[str, str]:
        logical = self._key(session_key)
        if slot_key and str(slot_key).strip():
            return logical, str(slot_key).strip()
        return logical, self.active_slot_key(logical)

    def session(self, session_key: str | None) -> TmuxAgentSession | None:
        """取该 key（或当前活跃 ``slot_key``）常驻的 tmux 会话对象。无则 None。"""
        return self._pool.peek(self.active_slot_key(session_key))

    def session_meta(self, session_key: str | None) -> dict[str, Any] | None:
        """返回该 key（或当前活跃 ``slot_key``）最近一次路由/启动元数据。"""
        return self._session_meta.get(self.active_slot_key(session_key))

    def active_session_keys(self) -> list[str]:
        """当前常驻的全部逻辑 ``conv_key``（内部池键为 ``slot_key``，向外归并逻辑对话键）。"""
        slot_to_conv = {
            slot: str(meta.get("conv_key") or slot)
            for slot, meta in self._session_meta.items()
            if isinstance(meta, dict)
        }
        keys: list[str] = []
        seen: set[str] = set()
        for raw_key in self._pool.active_ids():
            logical = slot_to_conv.get(raw_key, raw_key)
            if logical not in seen:
                keys.append(logical)
                seen.add(logical)
        if self._coreagent_keys:
            from frago.server.services import coreagent_runner
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            for slot in list(self._coreagent_keys):
                core_sid = (self._session_meta.get(slot) or {}).get(
                    "core_sid"
                ) or core_session_id_for_conv(slot)
                if coreagent_runner.running(core_sid):
                    logical = slot_to_conv.get(slot, slot)
                    if logical not in seen:
                        keys.append(logical)
                        seen.add(logical)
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

    def has_live_session(
        self, session_key: str | None, *, slot_key: str | None = None
    ) -> bool:
        """判断该 key（或指定 ``slot_key``）是否已有活跃常驻会话。"""
        _logical, key = self._resolve_pool_key(session_key, slot_key)
        if key in self._unsubmitted_bootstrap_keys:
            return False
        if key in self._coreagent_keys:
            return True
        if self._pool.has(key):
            session = self._pool.peek(key)
            return not (session is not None and hasattr(session, "is_alive") and not session.is_alive())
        return False

    @staticmethod
    def _has_existing_session_history(key: str, *, agent_kernel: str, cwd: str) -> bool:
        """只读检测磁盘/绑定表中是否已存在历史会话，供 warm() 避免向老会话发空轮。"""
        try:
            if agent_kernel == "coreagent":
                from frago.server.services.routing.channel_route_resolver import (
                    core_session_id_for_conv,
                )
                from frago.session import coreagent_store

                return coreagent_store.find_session_file(core_session_id_for_conv(key)) is not None
            if agent_kernel == "claude":
                from frago.agent_driver.drivers.claude import claude_session_uuid
                from frago.session.transcript_completion import locate_transcript

                return locate_transcript(claude_session_uuid(key), cwd=cwd) is not None
            if agent_kernel == "codex":
                from frago.session import codex_store

                return bool(codex_store.get_binding(key))
            if agent_kernel == "opencode":
                from frago.session import opencode_store

                return bool(opencode_store.get_binding(key))
            if agent_kernel == "agy":
                from frago.session import agy_store

                sid = agy_store.get_binding(key)
                if not sid:
                    return False
                return agy_store.conversation_exists(sid) or agy_store.transcript_path(sid).exists()
        except Exception:
            logger.debug(
                "Check existing session history failed for key=%s kernel=%s",
                key,
                agent_kernel,
                exc_info=True,
            )
        return False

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
        meta = self._session_meta.setdefault(key, {})
        meta["core_sid"] = core_sid
        meta["session_id"] = core_sid
        wait_s = float(timeout_s) if timeout_s is not None else coreagent_runner.WAIT_S
        is_new = (
            key in self._unsubmitted_bootstrap_keys
            or (key not in self._coreagent_keys and not coreagent_runner.running(core_sid))
        )

        effective_prompt = prompt
        if is_new and bootstrap:
            effective_prompt = coalesce_cold_start_prompt(bootstrap, prompt)
            self._unsubmitted_bootstrap_keys.add(key)

        if is_new and on_ready is not None:
            on_ready(key)

        act = coreagent_runner.send(
            core_sid,
            effective_prompt,
            cwd=cwd,
            profile_id=profile_id or None,
            extra_env=env,
            wait_s=wait_s,
        )
        self._coreagent_keys.add(key)
        self._unsubmitted_bootstrap_keys.discard(key)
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
        slot_key: str | None = None,
        generation: int | None = None,
    ) -> TurnResult:
        """取/建该 ``slot_key``（G1 兼容裸 ``conv_key``，G2+ 为 ``conv_key#g<N>``）常驻会话并投喂一轮。

        冷启动且伴随真实用户消息时，将系统约束/员工语境与首条用户消息合拼为单次提交，
        不再拆出独立初始化空跑轮。已存在常驻会话的常规热轮不触发 ``on_ready``。
        """
        logical_key, key = self._resolve_pool_key(session_key, slot_key)
        eff_kernel = self._default_kernel(agent_type)
        eff_cwd = cwd or self._cwd
        self._conv_active_slots[logical_key] = key

        if binding_fingerprint is not None:
            prev_fp = self._session_fingerprints.get(key)
            if prev_fp is not None and prev_fp != binding_fingerprint:
                self.evict(session_key, slot_key=key)
            self._session_fingerprints[key] = binding_fingerprint

        prev_meta = self._session_meta.get(key) or {}
        meta_entry: dict[str, Any] = {
            "agent_kernel": eff_kernel,
            "cwd": eff_cwd,
            "profile_id": profile_id or "",
            "employee_id": employee_id,
            "conv_key": logical_key,
            "slot_key": key,
        }
        if generation is not None:
            meta_entry["generation"] = int(generation)
        elif prev_meta.get("generation") is not None:
            meta_entry["generation"] = int(prev_meta["generation"])
        if prev_meta.get("session_id") and prev_meta.get("agent_kernel") == eff_kernel:
            meta_entry["session_id"] = prev_meta["session_id"]
        self._session_meta[key] = meta_entry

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
            native_sid = self._register_channel_session(
                logical_key,
                slot_key=key,
                generation=meta_entry.get("generation"),
                agent_kernel=eff_kernel,
                cwd=eff_cwd,
                employee_id=employee_id,
            )
            if native_sid:
                self._session_meta.setdefault(key, {})["session_id"] = native_sid
            return res

        is_new = key in self._unsubmitted_bootstrap_keys or not self._pool.has(key)
        effective_prompt = prompt
        if is_new and bootstrap:
            effective_prompt = coalesce_cold_start_prompt(bootstrap, prompt)
            self._unsubmitted_bootstrap_keys.add(key)

        if is_new and on_ready is not None:
            on_ready(logical_key)

        res = self._call_pool_run(
            effective_prompt,
            agent_type=eff_kernel,
            session_id=key,
            cwd=eff_cwd,
            conv_key=session_key,
            timeout_s=timeout_s,
            env=env,
            model=model,
        )
        self._unsubmitted_bootstrap_keys.discard(key)
        native_sid = self._register_channel_session(
            logical_key,
            slot_key=key,
            generation=meta_entry.get("generation"),
            agent_kernel=eff_kernel,
            cwd=eff_cwd,
            employee_id=employee_id,
        )
        if native_sid:
            self._session_meta.setdefault(key, {})["session_id"] = native_sid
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
        slot_key: str | None = None,
        generation: int | None = None,
    ) -> bool:
        """预热该 key（或当前活跃 ``slot_key``）的常驻会话（重启后预热用）。

        已活则直接复用返回 ``False``；磁盘上已有历史会话时仅恢复进程（``acquire``），
        不向模型发起独立空跑初始化轮。
        """
        logical_key, key = self._resolve_pool_key(session_key, slot_key)
        eff_kernel = self._default_kernel(agent_type)
        eff_cwd = cwd or self._cwd
        self._conv_active_slots[logical_key] = key

        if binding_fingerprint is not None:
            prev_fp = self._session_fingerprints.get(key)
            if prev_fp is not None and prev_fp != binding_fingerprint:
                self.evict(session_key, slot_key=key)
            self._session_fingerprints[key] = binding_fingerprint

        meta_entry: dict[str, Any] = {
            "agent_kernel": eff_kernel,
            "cwd": eff_cwd,
            "profile_id": profile_id or "",
            "employee_id": employee_id,
            "conv_key": logical_key,
            "slot_key": key,
        }
        if generation is not None:
            meta_entry["generation"] = int(generation)
        self._session_meta[key] = meta_entry

        has_history = self._has_existing_session_history(
            key, agent_kernel=eff_kernel, cwd=eff_cwd
        )

        if eff_kernel == "coreagent":
            from frago.server.services import coreagent_runner
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            core_sid = core_session_id_for_conv(key)
            self._session_meta[key]["core_sid"] = core_sid
            self._session_meta[key]["session_id"] = core_sid
            if coreagent_runner.running(core_sid):
                self._coreagent_keys.add(key)
                return False
            if has_history:
                if on_ready is not None:
                    on_ready(logical_key)
                self._register_channel_session(
                    logical_key,
                    slot_key=key,
                    generation=meta_entry.get("generation"),
                    agent_kernel=eff_kernel,
                    cwd=eff_cwd,
                    employee_id=employee_id,
                )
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
                on_ready(logical_key)
            native_sid = self._register_channel_session(
                logical_key,
                slot_key=key,
                generation=meta_entry.get("generation"),
                agent_kernel=eff_kernel,
                cwd=eff_cwd,
                employee_id=employee_id,
            )
            if native_sid:
                self._session_meta.setdefault(key, {})["session_id"] = native_sid
            return True

        if self._pool.has(key):
            session = self._pool.peek(key)
            if session is not None and session.is_alive():
                return False
        if bootstrap is not None and not has_history:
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
                on_ready(logical_key)
        else:
            self._call_pool_acquire(
                eff_kernel,
                key,
                eff_cwd,
                conv_key=session_key,
                env=env,
                model=model,
            )
            if has_history and on_ready is not None:
                on_ready(logical_key)
        native_sid = self._register_channel_session(
            logical_key,
            slot_key=key,
            generation=meta_entry.get("generation"),
            agent_kernel=eff_kernel,
            cwd=eff_cwd,
            employee_id=employee_id,
        )
        if native_sid:
            self._session_meta.setdefault(key, {})["session_id"] = native_sid
        return True

    @staticmethod
    def _register_channel_session(
        conv_key: str,
        *,
        slot_key: str | None = None,
        generation: int | None = None,
        agent_kernel: str,
        cwd: str,
        employee_id: str | None,
    ) -> str | None:
        """将外部渠道（如飞书）常驻会话登记到本体存储，并在认领完成时原子回填 ``channel_conversations``。"""
        try:
            from frago.server.services.routing.channel_route_resolver import (
                session_id_for_conv_kernel,
            )
            from frago.session.service import (
                SessionOntologyService,
                can_write_ontology_store,
            )

            eff_slot = str(slot_key or conv_key).strip()
            native_sid = str(
                session_id_for_conv_kernel(conv_key, agent_kernel, slot_key=eff_slot) or ""
            ).strip()
            if not native_sid or (
                agent_kernel in ("agy", "codex", "opencode") and native_sid in (conv_key, eff_slot)
            ):
                return None

            svc = SessionOntologyService()
            if not can_write_ontology_store(svc):
                return native_sid
            existing = svc.store.get(native_sid)
            clean_emp = (employee_id or "").strip() or None
            extra_payload: dict[str, Any] = {"conv_key": conv_key, "slot_key": eff_slot}
            if generation is not None:
                extra_payload["generation"] = int(generation)
            if existing is None:
                svc.launch_agent_session(
                    session_id=native_sid,
                    agent_kernel=agent_kernel,
                    origin="channel",
                    is_worker=False,
                    cwd=cwd,
                    employee_id=clean_emp,
                    extra=extra_payload,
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
                for ek, ev in extra_payload.items():
                    if existing.extra.get(ek) != ev:
                        existing.extra[ek] = ev
                        changed = True
                if changed:
                    svc.store.save(existing)

            # 若该 slot_key 正在等待认领回填，原子写回 active_session_id 与 superseded_by。
            if conv_key and conv_key != "__fallback__":
                svc.bind_claimed_channel_generation(
                    conv_key,
                    eff_slot,
                    native_sid,
                    agent_kernel=agent_kernel,
                    cwd=cwd,
                    employee_id=clean_emp,
                )
            return native_sid
        except Exception:
            logger.debug("Failed to register channel session for conv=%s", conv_key, exc_info=True)
            return None

    def compact(self, session_key: str | None) -> bool:
        """禁止对不支持的内核（如 agy/codex/opencode/coreagent）盲发 ``/compact``。"""
        from frago.agent_driver.pane_lock import pane_write_lock

        key = self.active_slot_key(session_key)
        if key in self._coreagent_keys:
            return False
        meta = self._session_meta.get(key) or {}
        kernel = str(meta.get("agent_kernel") or self._agent_type or "").strip().lower()
        session = self._pool.peek(key)
        if session is None:
            return False
        driver_type = str(
            getattr(getattr(session, "driver", None), "agent_type", None) or kernel
        ).strip().lower()
        if driver_type != "claude":
            logger.warning(
                "Refusing blind /compact on unsupported kernel=%s (slot=%s)",
                driver_type,
                key,
            )
            return False
        with pane_write_lock(tmux_name=getattr(session, "tmux_name", None), session_id=key):
            session.send_text("/compact")
            session.send_keys("Enter")
        return True

    def evict(
        self, session_key: str | None, *, slot_key: str | None = None
    ) -> bool:
        """驱逐该 key（或指定 ``slot_key``）的常驻会话。返回是否命中。"""
        logical_key, key = self._resolve_pool_key(session_key, slot_key)
        hit = self._pool.evict(key)
        meta = self._session_meta.pop(key, None)
        self._session_fingerprints.pop(key, None)
        self._unsubmitted_bootstrap_keys.discard(key)
        if self._conv_active_slots.get(logical_key) == key:
            self._conv_active_slots.pop(logical_key, None)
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

    def shutdown(self, *, detach_live_tmux: bool = False) -> None:
        """关闭全部常驻会话（server 停机用）。

        当 ``detach_live_tmux=True`` 时（8093 优雅重启场景），仅释放进程内池句柄而不杀在活
        tmux 会话，避免会话内触发重启时误杀正在执行的代理回合；新服务启动后经 ``_adopt``
        无损接管并继续监看投递。
        """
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
        self._unsubmitted_bootstrap_keys.clear()
        self._conv_active_slots.clear()
        if _accepts_kwarg(self._pool.shutdown, "detach_live_tmux"):
            self._pool.shutdown(detach_live_tmux=detach_live_tmux)
        else:
            self._pool.shutdown()
