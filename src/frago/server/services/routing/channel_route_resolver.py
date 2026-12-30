"""渠道会话路由与绑定热重载解析器（G3）。

职责：
1. 按优先级解析入站渠道会话 ``(channel, conv_key, reply_context)`` 应路由到的
   ``(employee_id, agent_kernel, profile_id, cwd, skills, env, model)``；
   优先级：``conv_key`` -> ``chat_id`` -> ``sender_id`` -> 渠道默认 -> 零配置回退。
2. 零配置回退时，若未安装 ``claude``，按 ``resolve_agent_core`` / 可用序或内置
   ``coreagent`` 兜底，不崩不空转。
3. 提供绑定配置的读取、强校验与原子写入热重载（供 API 与 CLI 共用），以及每场会话
   稳定的绑定指纹（``fingerprint``），供运行时检测改绑并驱逐重建常驻会话。

分层：服务层。禁止 import ``frago.cli``。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from frago.init import config_manager
from frago.init.agent_core import (
    core_installed,
    resolve_agent_core,
)
from frago.init.models import (
    ChannelSessionBinding,
    Config,
    TaskIngestionChannel,
    known_agent_cores,
)
from frago.server.services.profile_launch import (
    ProfileLaunchError,
    resolve_kernel_profile_launch,
)

logger = logging.getLogger(__name__)

_COREAGENT_CONV_NS = uuid.UUID("c04ea8e7-7a1d-4d62-9b1c-83b0f5e1a410")
_GEN_SLOT_SUFFIX_RE = re.compile(r"#g(\d+)$")


class ChannelRouteError(ValueError):
    """渠道绑定参数校验失败（对应 HTTP 400）。"""


class ChannelNotFoundError(KeyError):
    """目标渠道在 config.json 中不存在（对应 HTTP 404）。"""


def is_generation_slot_key(key: str) -> bool:
    """判断字符串是否已携带代际后缀（``<conv_key>#g<N>``）。"""
    return bool(_GEN_SLOT_SUFFIX_RE.search(str(key or "").strip()))


def strip_generation_slot_suffix(key: str) -> str:
    """剥离 ``#g<N>`` 后缀，返回逻辑 ``conv_key``。"""
    return _GEN_SLOT_SUFFIX_RE.sub("", str(key or "").strip())


def slot_key_for_generation(conv_key: str, generation: int) -> str:
    """为指定逻辑对话与代际生成规范 ``slot_key``（``G1`` 兼容存量裸 ``conv_key``，``G2+`` 用 ``conv_key#g<N>``）。"""
    base = strip_generation_slot_suffix(conv_key)
    gen = max(1, int(generation or 1))
    if gen <= 1:
        return base
    return f"{base}#g{gen}"


def resolve_active_slot_for_conv(
    conv_key: str,
    *,
    store: Any | None = None,
) -> tuple[str, int, str | None]:
    """从 ``channel_conversations`` 解析逻辑 ``conv_key`` 当前活跃的 ``(slot_key, active_generation, active_session_id)``。"""
    raw = str(conv_key or "").strip()
    if not raw:
        return "", 1, None
    m = _GEN_SLOT_SUFFIX_RE.search(raw)
    if m:
        return raw, max(1, int(m.group(1))), None
    try:
        from frago.session.store import get_default_session_store

        st = store if store is not None else get_default_session_store()
        row = st.get_channel_conversation(raw)
        if isinstance(row, dict):
            gen = max(1, int(row.get("active_generation") or 1))
            slot = str(row.get("slot_key") or "").strip() or slot_key_for_generation(raw, gen)
            active_sid = str(row.get("active_session_id") or "").strip() or None
            return slot, gen, active_sid
    except Exception:  # noqa: BLE001
        logger.debug("Lookup channel_conversations slot failed for conv=%s", raw, exc_info=True)
    return raw, 1, None


def core_session_id_for_conv(conv_key: str) -> str:
    """为指定 ``slot_key`` / ``conv_key`` 派生确定性的 ``core_<hex32>`` CoreAgent 会话 ID。"""
    return f"core_{uuid.uuid5(_COREAGENT_CONV_NS, conv_key).hex}"


def session_id_for_conv_kernel(
    conv_key: str,
    agent_kernel: str,
    *,
    slot_key: str | None = None,
) -> str:
    """按内核类型返回 ``conv_key`` 当前代（或显式 ``slot_key``）对应的规范会话 ID。

    - 若未显式传入 ``slot_key`` 且 ``conv_key`` 不含 ``#g<N>``，优先查询 ``channel_conversations``
      当前活跃代的 ``slot_key`` / ``active_session_id``；
    - ``G1`` 保持 100% 存量兼容（``slot_key == conv_key``），``G2+`` 使用 ``conv_key#g<N>``。
    """
    kernel = (agent_kernel or "").strip().lower()
    if slot_key:
        effective_slot = str(slot_key).strip()
        active_sid = None
        active_gen = 1
    elif is_generation_slot_key(conv_key):
        effective_slot = str(conv_key).strip()
        active_sid = None
        active_gen = 2
    else:
        effective_slot, active_gen, active_sid = resolve_active_slot_for_conv(conv_key)
        if active_sid and active_gen >= 2:
            if kernel == "coreagent" and active_sid.startswith("core_"):
                return active_sid
            if kernel != "coreagent" and not active_sid.startswith("core_"):
                return active_sid

    if kernel == "coreagent":
        return core_session_id_for_conv(effective_slot)
    if kernel == "claude":
        from frago.agent_driver.drivers.claude import claude_session_uuid

        return claude_session_uuid(effective_slot)
    if kernel == "codex":
        from frago.session import codex_store

        bound = codex_store.get_binding(effective_slot)
        if bound:
            return bound
        return active_sid if (active_sid and active_gen >= 2) else effective_slot
    if kernel == "opencode":
        from frago.session import opencode_store

        bound = opencode_store.get_binding(effective_slot)
        if bound:
            return bound
        return active_sid if (active_sid and active_gen >= 2) else effective_slot
    if kernel == "agy":
        from frago.session import agy_store

        bound = agy_store.get_binding(effective_slot)
        if bound:
            return bound
        return active_sid if (active_sid and active_gen >= 2) else effective_slot
    return active_sid or effective_slot


def _resolve_fallback_kernel(configured_pref: str | None = None) -> str:
    """零配置兜底内核：优先偏好（若活跃且已装），否则回退 ``role_kernel_decision`` / ``resolve_agent_core`` / ``coreagent``。"""
    from frago.init.agent_core import role_kernel_decision
    from frago.ontology.runtime import ROLE_MAIN, is_kernel_disabled

    pref = (configured_pref or config_manager.get_agent_core() or "").strip()
    if not pref or is_kernel_disabled(pref):
        decision = role_kernel_decision(ROLE_MAIN, main_agent_kernel=pref or None)
        if core_installed(decision.resolved_kernel):
            return decision.resolved_kernel
        pref = decision.resolved_kernel
    resolved, _note = resolve_agent_core(pref)
    if core_installed(resolved):
        return resolved
    try:
        from frago.server.services.workbench_agents import default_agent

        selectable = default_agent()
        if selectable:
            return selectable
    except Exception:  # noqa: BLE001
        pass
    return resolved


def _load_employee_record(employee_id: str) -> Any | None:
    try:
        from frago.employee.store import get_post

        return get_post(employee_id)
    except Exception:  # noqa: BLE001
        logger.debug("Load employee record %r failed", employee_id, exc_info=True)
        return None


def _build_employee_business_context(employee_id: str) -> str:
    try:
        from frago.employee.service import EmployeeOntologyService

        return EmployeeOntologyService().build_business_context_block(employee_id)
    except Exception:  # noqa: BLE001
        logger.debug("Build business context for %r failed", employee_id, exc_info=True)
        return ""


@dataclass
class ResolvedChannelRoute:
    """单次渠道会话解析产物（不可变语义快照）。"""

    channel: str
    conv_key: str
    employee_id: str | None = None
    agent_kernel: str = "coreagent"
    profile_id: str = ""
    cwd: str = ""
    skills: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    model: str | None = None
    kernel_profile_id: str | None = None
    matched_by: str = "fallback"
    fingerprint: str = ""
    business_context_block: str = ""
    tenant_trust_tier: str = "unclassified"
    reply_style: str = "card"


def _compute_fingerprint(
    *,
    employee_id: str | None,
    agent_kernel: str,
    profile_id: str,
    cwd: str,
    skills: list[str],
    tenant_trust_tier: str = "unclassified",
    reply_style: str = "card",
) -> str:
    payload = {
        "employee_id": employee_id or "",
        "agent_kernel": agent_kernel,
        "profile_id": profile_id or "",
        "cwd": cwd,
        "skills": sorted(skills),
        "tenant_trust_tier": tenant_trust_tier,
        "reply_style": reply_style,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _binding_matches(
    binding: ChannelSessionBinding,
    *,
    conv_key: str,
    chat_id: str,
    sender_id: str,
) -> tuple[bool, int, str]:
    """判定单条绑定是否命中，返回 ``(是否命中, 优先级数字越小越高, 命中方式)``。"""
    if not binding.enabled:
        return False, 99, ""
    if binding.match_conv_key is not None and binding.match_conv_key != conv_key:
        return False, 99, ""
    if binding.match_chat_id is not None and binding.match_chat_id != chat_id:
        return False, 99, ""
    if binding.match_sender_id is not None and binding.match_sender_id != sender_id:
        return False, 99, ""

    if binding.match_conv_key is not None:
        return True, 1, "conv_key"
    if binding.match_chat_id is not None:
        return True, 2, "chat_id"
    if binding.match_sender_id is not None:
        return True, 3, "sender_id"
    return False, 99, ""


class ChannelRouteResolver:
    """读取/热重载 ``config.json -> task_ingestion.channels`` 并解析路由。"""

    def __init__(self) -> None:
        self._config: Config | None = None
        self._config_mtime_ns: int | None = None
        self._config_path_snapshot: Path | None = None

    def _current_config(self) -> Config:
        cfg_path = config_manager.CONFIG_PATH
        try:
            mtime_ns = cfg_path.stat().st_mtime_ns if cfg_path.exists() else None
        except OSError:
            mtime_ns = None

        if (
            self._config is not None
            and self._config_path_snapshot == cfg_path
            and self._config_mtime_ns == mtime_ns
        ):
            return self._config

        loaded = config_manager.load_config()
        self._config = loaded
        self._config_mtime_ns = mtime_ns
        self._config_path_snapshot = cfg_path
        return loaded

    def reload(self, config: Config | None = None) -> Config:
        """显式热重载路由配置（``PUT /api/channels/.../bindings`` 或 CLI 写盘后调用）。"""
        cfg_path = config_manager.CONFIG_PATH
        loaded = config if config is not None else config_manager.load_config()
        try:
            mtime_ns = cfg_path.stat().st_mtime_ns if cfg_path.exists() else None
        except OSError:
            mtime_ns = None
        self._config = loaded
        self._config_mtime_ns = mtime_ns
        self._config_path_snapshot = cfg_path
        return loaded

    def _find_channel(self, config: Config, channel_name: str) -> TaskIngestionChannel | None:
        target = (channel_name or "").strip()
        for ch in config.task_ingestion.channels:
            if ch.name == target:
                return ch
        return None

    def get_channel_bindings(self, channel_name: str) -> dict[str, Any]:
        """返回指定渠道的默认绑定与规则列表（渠道不存在时抛 ``ChannelNotFoundError``）。"""
        config = self._current_config()
        ch = self._find_channel(config, channel_name)
        if ch is None:
            raise ChannelNotFoundError(f"Channel '{channel_name}' not found")
        from frago.channel_outbound_guard import resolve_employee_audience
        from frago.ontology.runtime import resolve_effective_reply_style

        emp_aud = resolve_employee_audience(ch.default_employee_id)
        eff_style = resolve_effective_reply_style(
            ch.reply_style,
            tenant_trust_tier=ch.tenant_trust_tier,
            employee_audience=emp_aud,
        )
        return {
            "channel": ch.name,
            "default_employee_id": ch.default_employee_id,
            "default_agent_kernel": ch.default_agent_kernel,
            "default_profile_id": ch.default_profile_id,
            "tenant_trust_tier": ch.tenant_trust_tier,
            "tenant_label": ch.tenant_label,
            "reply_style": ch.reply_style,
            "effective_reply_style": eff_style,
            "bindings": [b.model_dump() for b in ch.bindings],
        }

    def validate_and_build_channel_update(
        self,
        ch: TaskIngestionChannel,  # noqa: ARG002
        *,
        default_employee_id: str | None = None,
        default_agent_kernel: str | None = None,
        default_profile_id: str | None = None,
        bindings: list[dict[str, Any] | ChannelSessionBinding] | None = None,
        config: Config | None = None,
    ) -> tuple[str | None, str | None, str | None, list[ChannelSessionBinding]]:
        """写入前强校验 ``employee_id`` / ``agent_kernel`` / ``profile_id`` 与规则结构。"""
        from frago.employee.store import get_post

        cfg_pref = config.agent_core if config is not None else None
        allowed_kernels = known_agent_cores()

        clean_def_emp = (default_employee_id or "").strip() or None
        clean_def_kernel = (default_agent_kernel or "").strip() or None
        clean_def_profile = (default_profile_id or "").strip() or None

        if clean_def_kernel and clean_def_kernel not in allowed_kernels:
            raise ChannelRouteError(
                f"Unknown default_agent_kernel {clean_def_kernel!r}; "
                f"expected one of {sorted(allowed_kernels)}"
            )

        def_emp_record = None
        if clean_def_emp:
            def_emp_record = get_post(clean_def_emp)
            if def_emp_record is None:
                raise ChannelRouteError(f"Employee '{clean_def_emp}' does not exist")

        def_effective_kernel = (
            clean_def_kernel
            or (def_emp_record.agent_kernel if def_emp_record is not None else None)
            or _resolve_fallback_kernel(cfg_pref)
        )
        if clean_def_profile:
            try:
                resolve_kernel_profile_launch(def_effective_kernel, clean_def_profile)
            except ProfileLaunchError as exc:
                raise ChannelRouteError(str(exc)) from exc

        parsed_bindings: list[ChannelSessionBinding] = []
        for idx, raw_b in enumerate(bindings or []):
            try:
                b = (
                    raw_b
                    if isinstance(raw_b, ChannelSessionBinding)
                    else ChannelSessionBinding.model_validate(raw_b)
                )
            except Exception as exc:
                raise ChannelRouteError(f"Invalid binding at index {idx}: {exc}") from exc

            b_emp_record = None
            if b.employee_id:
                b_emp_record = get_post(b.employee_id)
                if b_emp_record is None:
                    raise ChannelRouteError(
                        f"Binding[{idx}] employee '{b.employee_id}' does not exist"
                    )

            if b.agent_kernel and b.agent_kernel not in allowed_kernels:
                raise ChannelRouteError(
                    f"Binding[{idx}] unknown agent_kernel {b.agent_kernel!r}"
                )

            eff_kernel = (
                b.agent_kernel
                or clean_def_kernel
                or (b_emp_record.agent_kernel if b_emp_record is not None else None)
                or (def_emp_record.agent_kernel if def_emp_record is not None else None)
                or _resolve_fallback_kernel(cfg_pref)
            )
            eff_profile = b.profile_id if b.profile_id is not None else clean_def_profile
            if eff_profile:
                try:
                    resolve_kernel_profile_launch(eff_kernel, eff_profile)
                except ProfileLaunchError as exc:
                    raise ChannelRouteError(f"Binding[{idx}] {exc}") from exc

            parsed_bindings.append(b)

        return clean_def_emp, clean_def_kernel, clean_def_profile, parsed_bindings

    def update_channel_bindings(
        self,
        channel_name: str,
        *,
        default_employee_id: str | None = None,
        default_agent_kernel: str | None = None,
        default_profile_id: str | None = None,
        tenant_trust_tier: str | None = None,
        tenant_label: str | None = None,
        reply_style: str | None = None,
        bindings: list[dict[str, Any] | ChannelSessionBinding] | None = None,
    ) -> dict[str, Any]:
        """校验、原子落盘到 ``config.json`` 并立即热重载路由。"""
        from frago.channel_outbound_guard import resolve_employee_audience
        from frago.ontology.runtime import (
            CHANNEL_REPLY_STYLES,
            CHANNEL_TENANT_TRUST_TIERS,
            resolve_effective_reply_style,
        )

        config = config_manager.load_config()
        ch = self._find_channel(config, channel_name)
        if ch is None:
            raise ChannelNotFoundError(f"Channel '{channel_name}' not found")

        clean_emp, clean_kernel, clean_profile, parsed_bindings = (
            self.validate_and_build_channel_update(
                ch,
                default_employee_id=default_employee_id,
                default_agent_kernel=default_agent_kernel,
                default_profile_id=default_profile_id,
                bindings=bindings,
                config=config,
            )
        )

        if tenant_trust_tier is not None:
            clean_tier = str(tenant_trust_tier).strip().lower()
            if clean_tier not in CHANNEL_TENANT_TRUST_TIERS:
                raise ChannelRouteError(
                    f"Unknown tenant_trust_tier {tenant_trust_tier!r}; "
                    f"expected one of {list(CHANNEL_TENANT_TRUST_TIERS)}"
                )
            ch.tenant_trust_tier = clean_tier  # type: ignore[assignment]
        if tenant_label is not None:
            ch.tenant_label = str(tenant_label).strip() or None
        if reply_style is not None:
            clean_style = str(reply_style).strip().lower()
            if not clean_style or clean_style == "auto":
                ch.reply_style = None
            elif clean_style in CHANNEL_REPLY_STYLES:
                ch.reply_style = clean_style  # type: ignore[assignment]
            else:
                raise ChannelRouteError(
                    f"Unknown reply_style {reply_style!r}; "
                    f"expected 'auto' or one of {list(CHANNEL_REPLY_STYLES)}"
                )

        ch.default_employee_id = clean_emp
        ch.default_agent_kernel = clean_kernel
        ch.default_profile_id = clean_profile
        ch.bindings = parsed_bindings

        config_manager.save_config(config)
        self.reload(config)

        # 若 PrimaryAgentService 已实例化，同步触发其路由缓存刷新
        try:
            from frago.server.services.primary_agent_service import PrimaryAgentService

            if PrimaryAgentService._instance is not None:
                PrimaryAgentService._instance.reload_channel_routes()
        except Exception:  # noqa: BLE001
            logger.debug("Notify PrimaryAgentService on binding reload skipped", exc_info=True)

        emp_aud = resolve_employee_audience(ch.default_employee_id)
        eff_style = resolve_effective_reply_style(
            ch.reply_style,
            tenant_trust_tier=ch.tenant_trust_tier,
            employee_audience=emp_aud,
        )
        return {
            "channel": ch.name,
            "default_employee_id": ch.default_employee_id,
            "default_agent_kernel": ch.default_agent_kernel,
            "default_profile_id": ch.default_profile_id,
            "tenant_trust_tier": ch.tenant_trust_tier,
            "tenant_label": ch.tenant_label,
            "reply_style": ch.reply_style,
            "effective_reply_style": eff_style,
            "bindings": [b.model_dump() for b in ch.bindings],
            "reloaded": True,
        }

    def resolve(
        self,
        channel: str,
        conv_key: str,
        reply_context: dict[str, Any] | None = None,
    ) -> ResolvedChannelRoute:
        """解析某条入站消息/会话的有效路由与进程隔离上下文。"""
        config = self._current_config()
        rc = reply_context if isinstance(reply_context, dict) else {}
        ch_name = (channel or "").strip()
        if (not ch_name or ch_name == "cli") and ":" in (conv_key or ""):
            from frago.server.services.routing.conv_key import channel_from_conv_key

            known = [c.name for c in config.task_ingestion.channels if c.name]
            candidate_ch = channel_from_conv_key(conv_key, known_channels=known)
            if candidate_ch and (
                not ch_name or self._find_channel(config, candidate_ch) is not None
            ):
                ch_name = candidate_ch

        chat_id = str(rc.get("chat_id") or "").strip()
        sender_id = str(rc.get("sender_id") or rc.get("sender") or "").strip()

        ch = self._find_channel(config, ch_name) if ch_name else None

        matched_binding: ChannelSessionBinding | None = None
        matched_by = "fallback"
        best_rank = 99

        if ch is not None:
            for binding in ch.bindings:
                ok, rank, mode = _binding_matches(
                    binding,
                    conv_key=conv_key,
                    chat_id=chat_id,
                    sender_id=sender_id,
                )
                if ok and rank < best_rank:
                    matched_binding = binding
                    matched_by = mode
                    best_rank = rank
                    if rank == 1:
                        break

        if matched_binding is None and ch is not None and any(
            (ch.default_employee_id, ch.default_agent_kernel, ch.default_profile_id)
        ):
            matched_by = "channel_default"

        employee_id = (
            (matched_binding.employee_id if matched_binding else None)
            or (ch.default_employee_id if ch else None)
        )
        emp_record = _load_employee_record(employee_id) if employee_id else None

        from frago.ontology.runtime import is_kernel_disabled

        emp_pinned_kernel = (
            emp_record.agent_kernel
            if emp_record is not None
            and getattr(emp_record, "kernel_mode", "follow_main") == "pinned"
            and emp_record.agent_kernel
            and not is_kernel_disabled(emp_record.agent_kernel)
            else None
        )
        raw_binding_kernel = matched_binding.agent_kernel if matched_binding else None
        raw_ch_kernel = ch.default_agent_kernel if ch else None
        if raw_binding_kernel and is_kernel_disabled(raw_binding_kernel):
            logger.warning(
                "Channel binding kernel %r is temporarily disabled (conv=%s); falling back to active main kernel",
                raw_binding_kernel,
                conv_key,
            )
            raw_binding_kernel = None
        if raw_ch_kernel and is_kernel_disabled(raw_ch_kernel):
            logger.warning(
                "Channel default_agent_kernel %r is temporarily disabled (conv=%s); falling back to active main kernel",
                raw_ch_kernel,
                conv_key,
            )
            raw_ch_kernel = None

        agent_kernel = (
            raw_binding_kernel
            or raw_ch_kernel
            or emp_pinned_kernel
            or _resolve_fallback_kernel(config.main_agent_kernel or config.agent_core)
        )

        profile_id = (
            (matched_binding.profile_id if matched_binding else None)
            or (ch.default_profile_id if ch else None)
            or ""
        )

        if matched_binding is not None and matched_binding.cwd:
            cwd = matched_binding.cwd
        elif emp_record is not None and getattr(emp_record, "cwd", ""):
            cwd = emp_record.cwd
        elif emp_record is not None:
            from frago.employee.store import frago_home

            cwd = str(frago_home())
        else:
            cwd = str(Path.home())

        skills: list[str] = (
            list(getattr(emp_record, "skills", None) or [])
            if emp_record is not None
            else []
        )

        env: dict[str, str] = {}
        model: str | None = None
        kernel_profile_id: str | None = None
        if profile_id:
            try:
                spec = resolve_kernel_profile_launch(agent_kernel, profile_id)
                env.update(spec.env)
                model = spec.model
                kernel_profile_id = spec.kernel_profile_id
            except ProfileLaunchError as exc:
                logger.warning(
                    "Invalid profile %r for kernel %r (conv=%s): %s; ignoring profile",
                    profile_id,
                    agent_kernel,
                    conv_key,
                    exc,
                )
                profile_id = ""

        # 计算租户信任分级（通道配置 ∩ 员工受众最严交集，缺省 Fail-Closed 为 unclassified）
        # 以及生效回复风格（显式单通道覆盖 > 受众差异化默认预设）
        from frago.ontology.runtime import (
            effective_tenant_trust_tier,
            resolve_effective_reply_style,
        )

        emp_rp = getattr(emp_record, "reporting_profile", None) if emp_record is not None else None
        emp_audience = (
            str(emp_rp.get("audience") or "").strip().lower()
            if isinstance(emp_rp, dict)
            else str(getattr(emp_rp, "audience", "") or "").strip().lower()
        ) or None
        raw_ch_tier = getattr(ch, "tenant_trust_tier", None) if ch is not None else None
        eff_trust_tier = effective_tenant_trust_tier(
            raw_ch_tier,
            employee_audience=emp_audience,
        )
        raw_ch_style = getattr(ch, "reply_style", None) if ch is not None else None
        eff_reply_style = resolve_effective_reply_style(
            raw_ch_style,
            tenant_trust_tier=eff_trust_tier,
            employee_audience=emp_audience,
        )

        # 注入会话身份与员工隔离环境变量
        if conv_key:
            env["FRAGO_CONV_KEY"] = conv_key
        if ch_name and ch_name != "cli":
            from frago.server.services.channel_policy import normalize_channel_family

            env["FRAGO_SESSION_ORIGIN"] = "channel"
            env["FRAGO_CHANNEL"] = normalize_channel_family(ch_name)
            env["FRAGO_CHANNEL_INSTANCE"] = ch_name
            env["FRAGO_TENANT_TRUST_TIER"] = eff_trust_tier
            env["FRAGO_REPLY_STYLE"] = eff_reply_style
            env["FRAGO_SURFACE"] = "channel"
            eff_secret_profile = (
                (ch.secret_profile if ch is not None and ch.secret_profile else "")
                or str(rc.get("secret_profile") or "").strip()
                or (ch_name.split(":", 1)[1].strip() if ":" in ch_name else "")
            )
            if eff_secret_profile:
                env["FRAGO_SECRET_PROFILE"] = eff_secret_profile
            if chat_id:
                env["FRAGO_CHAT_ID"] = chat_id
            rc_chat_type = str(rc.get("chat_type") or "").strip().lower()
            if rc_chat_type:
                env["FRAGO_CHAT_TYPE"] = rc_chat_type
            rc_open_id = str(rc.get("open_id") or rc.get("sender_id") or "").strip()
            if rc_open_id:
                env["FRAGO_SENDER_OPEN_ID"] = rc_open_id
        elif "FRAGO_SESSION_ORIGIN" not in env:
            env["FRAGO_SESSION_ORIGIN"] = "web"
            env.setdefault("FRAGO_SURFACE", "webui")

        if employee_id:
            env["FRAGO_EMPLOYEE_ID"] = employee_id
            env["FRAGO_AGENT_ROLE"] = "employee"
            with contextlib.suppress(Exception):
                from frago.employee.service import resolve_employee_role_type

                emp_role_type = resolve_employee_role_type(employee_id)
                if emp_role_type:
                    env["FRAGO_EMPLOYEE_ROLE_TYPE"] = emp_role_type
        else:
            env["FRAGO_AGENT_ROLE"] = "primary"

        business_context_block = (
            _build_employee_business_context(employee_id) if employee_id else ""
        )

        fingerprint = _compute_fingerprint(
            employee_id=employee_id,
            agent_kernel=agent_kernel,
            profile_id=profile_id,
            cwd=cwd,
            skills=skills,
            tenant_trust_tier=eff_trust_tier,
            reply_style=eff_reply_style,
        )

        return ResolvedChannelRoute(
            channel=ch_name,
            conv_key=conv_key,
            employee_id=employee_id,
            agent_kernel=agent_kernel,
            profile_id=profile_id,
            cwd=cwd,
            skills=skills,
            env=env,
            model=model,
            kernel_profile_id=kernel_profile_id,
            matched_by=matched_by,
            fingerprint=fingerprint,
            business_context_block=business_context_block,
            tenant_trust_tier=eff_trust_tier,
            reply_style=eff_reply_style,
        )


_default_resolver: ChannelRouteResolver | None = None


def get_channel_route_resolver() -> ChannelRouteResolver:
    """获取进程级共享路由解析器实例。"""
    global _default_resolver
    if _default_resolver is None:
        _default_resolver = ChannelRouteResolver()
    return _default_resolver
