"""PA 会话滚动切代 / 三轴水位评估 / 显式 /new & /handoff 口令与旧 compact 兼容收口（WP-2）。

接 svc 首参的自由函数；模块常量（fallback_key / 轮换阈值）由门面传入，避免与
primary_agent_service.py 循环导入。跨方法调用一律走 svc.<method>（与门面委托一致）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from frago.ontology.runtime import CHANNEL_ROLLOVER_POLICY_DEFAULTS
from frago.server.services.primary import watcher as pa_watcher

logger = logging.getLogger(__name__)

# 显式人类逃生舱标准回执文案（严格遵守 04-pm-release-decision.md §1.3）。
MANUAL_NEW_BARE_REPLY = "已开启全新对话，不带入前情，直接发新任务即可。"
MANUAL_HANDOFF_BARE_REPLY = "已轻装换场并保留核心前情，继续聊就行。"
MANUAL_ACTIVE_DISPATCH_SUFFIX = "进行中的后台任务完成后会自动回到这里汇报。"

# 剥离飞书/IM 消息开头 @机器人 标记（支持 <at ...>...</at> 与 @Name 空白分隔形式）。
_LEADING_AT_TAG_RE = re.compile(r"^(?:<at\b[^>]*>.*?</at>\s*)+", re.IGNORECASE | re.DOTALL)
_LEADING_AT_TEXT_RE = re.compile(r"^(?:@[^\s@]+\s+)+")


@dataclass(frozen=True)
class ExplicitRolloverCommand:
    """解析后的显式 ``/new`` 或 ``/handoff`` 逃生舱指令。"""

    kind: str  # "new" | "handoff"
    carry_context: bool
    body: str
    raw_text: str


@dataclass(frozen=True)
class RolloverEvaluation:
    """Phase A 三轴滚动策略评估结论。"""

    action: str  # "none" | "defer" | "pending"
    tier: str = "soft"  # "soft" | "hard"
    reason: str = ""
    deferred_by: str | None = None


@dataclass(frozen=True)
class PreparedRollover:
    """Phase B 已持久化 ``SessionHandoffArtifact`` 且进入 ``rolling_over`` 的待切换计划。"""

    conv_key: str
    from_generation: int
    to_generation: int
    from_session_id: str
    to_session_id: str | None
    old_slot_key: str
    new_slot_key: str
    carry_context: bool
    trigger_tier: str  # "soft" | "hard" | "manual"
    reason: str
    artifact: dict[str, Any]
    has_active_dispatches: bool = False
    has_pending_decisions: bool = False
    reused_artifact: bool = False


def load_rollover_policy(
    svc: Any | None = None,
    *,
    channel: str = "",
    conv_key: str = "",
    employee_id: str | None = None,
) -> dict[str, Any]:
    """加载三轴默认滚动策略（零配置默认开启，支持 config.json 局部覆写）。"""
    policy: dict[str, Any] = dict(CHANNEL_ROLLOVER_POLICY_DEFAULTS)
    override_cfg = getattr(svc, "_rollover_policy_override", None) if svc is not None else None
    if isinstance(override_cfg, Mapping):
        policy.update(override_cfg)
    try:
        from frago.init import config_manager

        if config_manager.CONFIG_PATH.is_file():
            raw = json.loads(config_manager.CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                pa_cfg = raw.get("primary_agent")
                roll = pa_cfg.get("rollover") if isinstance(pa_cfg, dict) else None
                if isinstance(roll, dict):
                    for k, v in roll.items():
                        if k not in ("channels", "employees", "conversations"):
                            policy[k] = v
                    ch_map = roll.get("channels")
                    if channel and isinstance(ch_map, dict) and isinstance(ch_map.get(channel), dict):
                        policy.update(ch_map[channel])
                    emp_map = roll.get("employees")
                    if employee_id and isinstance(emp_map, dict) and isinstance(emp_map.get(employee_id), dict):
                        policy.update(emp_map[employee_id])
                    conv_map = roll.get("conversations")
                    if conv_key and isinstance(conv_map, dict) and isinstance(conv_map.get(conv_key), dict):
                        policy.update(conv_map[conv_key])
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return policy


def _strip_leading_mentions(text: str) -> tuple[str, bool]:
    """剥离消息开头 ``@机器人`` / ``<at ...>`` 标签，返回 ``(剥离后正文, 是否含前置提及)``。"""
    cur = text.strip()
    saw_mention = False
    while True:
        nxt = _LEADING_AT_TAG_RE.sub("", cur).strip()
        if nxt != cur:
            saw_mention = True
            cur = nxt
            continue
        nxt = _LEADING_AT_TEXT_RE.sub("", cur).strip()
        if nxt != cur:
            saw_mention = True
            cur = nxt
            continue
        break
    return cur, saw_mention


def parse_explicit_rollover_command(
    group: list[dict[str, Any]],
) -> ExplicitRolloverCommand | None:
    """严格按词边界与群聊触发门禁解析 ``/new`` / ``/handoff`` 指令。

    - 仅剥离 ``@机器人`` 与首尾空白后整条等于 ``/new``/``/handoff`` 或以其加空白开头才拦截；
    - 正文中间含 ``/new``（URL、路径等）严禁误触发；
    - 群聊（``chat_type == 'group'``）仅在满足触发门禁（``mentioned`` / ``trigger_matched`` / 含前置 ``@``）时受理。
    """
    user_msgs = [
        m for m in group if isinstance(m, dict) and m.get("type") == "user_message"
    ]
    if len(user_msgs) != 1:
        return None
    msg = user_msgs[0]
    raw_text = str(msg.get("prompt") or "")
    stripped, saw_mention = _strip_leading_mentions(raw_text)
    if not stripped:
        return None

    rc = msg.get("reply_context") if isinstance(msg.get("reply_context"), dict) else {}
    chat_type = str(rc.get("chat_type") or "").strip().lower()
    if chat_type == "group":
        gate_ok = (
            bool(rc.get("mentioned"))
            or bool(rc.get("trigger_matched"))
            or bool(msg.get("mentioned"))
            or saw_mention
        )
        if not gate_ok:
            return None

    for cmd_token, kind, carry in (
        ("/new", "new", False),
        ("/handoff", "handoff", True),
    ):
        if stripped == cmd_token:
            return ExplicitRolloverCommand(
                kind=kind, carry_context=carry, body="", raw_text=raw_text
            )
        if stripped.startswith(cmd_token) and stripped[len(cmd_token)].isspace():
            body = stripped[len(cmd_token) :].strip()
            return ExplicitRolloverCommand(
                kind=kind, carry_context=carry, body=body, raw_text=raw_text
            )
    return None


def format_manual_rollover_reply(
    cmd: ExplicitRolloverCommand,
    *,
    has_active_dispatches: bool = False,
) -> str:
    """生成裸发 ``/new`` 或 ``/handoff`` 的标准纯文本回执。"""
    base = MANUAL_NEW_BARE_REPLY if cmd.kind == "new" else MANUAL_HANDOFF_BARE_REPLY
    if has_active_dispatches:
        return f"{base}{MANUAL_ACTIVE_DISPATCH_SUFFIX}"
    return base


def check_active_dispatches_for_conv(
    session_id: str | None,
    conv_key: str | None,
) -> bool:
    """判定该会话（或逻辑对话）是否存在活跃 ``AsyncDispatchJob``。"""
    clean_sid = str(session_id or "").strip()
    clean_conv = str(conv_key or "").strip()
    if not clean_sid and not clean_conv:
        return False
    try:
        from frago.session.async_dispatch import list_dispatch_jobs

        for job in list_dispatch_jobs(active_only=True, _reconcile=False):
            if clean_sid and str(job.caller_session_id or "").strip() == clean_sid:
                return True
            if clean_conv and str(getattr(job, "caller_conv_key", "") or "").strip() == clean_conv:
                return True
    except Exception:  # noqa: BLE001
        logger.debug("Check active dispatches failed for conv=%s", clean_conv, exc_info=True)
    return False


def list_pending_decisions_for_conv(conv_key: str | None) -> list[dict[str, Any]]:
    """查询指定 ``conv_key`` 当前处于 ``pending``/``snoozed`` 的决策卡（测试与运行时共用）。"""
    clean_conv = str(conv_key or "").strip()
    if not clean_conv:
        return []
    try:
        from frago.decision_inbox.service import get_decision_inbox_service

        inbox = get_decision_inbox_service()
        return list(inbox.list_items(statuses=("pending", "snoozed"), conv_key=clean_conv))
    except Exception:  # noqa: BLE001
        logger.debug("Check pending decisions failed for conv=%s", clean_conv, exc_info=True)
        return []


def evaluate_rollover_policy(
    *,
    watermark: Any | None,
    user_turns: int = 0,
    assistant_steps: int = 0,
    last_user_activity_at: float | None = None,
    now_ts: float | None = None,
    has_active_dispatches: bool = False,
    has_pending_decisions: bool = False,
    policy: Mapping[str, Any] | None = None,
) -> RolloverEvaluation:
    """三轴复合默认策略评估（含 PM 三条防呆：未知模型不除零、冷却防震荡、软阈值在途暂缓）。"""
    cfg = dict(CHANNEL_ROLLOVER_POLICY_DEFAULTS)
    if policy:
        cfg.update(policy)
    if not cfg.get("enabled", True):
        return RolloverEvaluation(action="none", reason="disabled")

    now = float(time.time() if now_ts is None else now_ts)
    if watermark is not None:
        wm_steps = int(getattr(watermark, "assistant_steps", 0) or 0)
        wm_user = int(getattr(watermark, "user_turns", 0) or 0)
        wm_tokens = int(getattr(watermark, "context_tokens", 0) or 0)
        wm_window = getattr(watermark, "context_window", None)
        wm_ratio = getattr(watermark, "context_ratio", None)
        wm_degraded = bool(getattr(watermark, "degraded", False))
    else:
        wm_steps = 0
        wm_user = 0
        wm_tokens = 0
        wm_window = None
        wm_ratio = None
        wm_degraded = True

    eff_steps = max(0, int(assistant_steps or 0), wm_steps)
    eff_user_turns = max(0, int(user_turns or 0), wm_user)
    eff_tokens = max(0, wm_tokens)

    # PM Guard #1: degraded / unknown model / zero window MUST NOT compute or trust ratio.
    safe_ratio: float | None = None
    if (
        not wm_degraded
        and isinstance(wm_window, int)
        and not isinstance(wm_window, bool)
        and wm_window > 0
        and isinstance(wm_ratio, (int, float))
        and not isinstance(wm_ratio, bool)
    ):
        safe_ratio = float(wm_ratio)

    hard_steps = int(cfg.get("hard_assistant_steps", 100))
    hard_tokens = int(cfg.get("hard_context_tokens", 320_000))
    hard_ratio = float(cfg.get("hard_context_ratio", 0.65))
    soft_steps = int(cfg.get("soft_assistant_steps", 60))
    soft_user_turns = int(cfg.get("soft_user_turns", 25))
    soft_tokens = int(cfg.get("soft_context_tokens", 180_000))
    soft_ratio = float(cfg.get("soft_context_ratio", 0.35))
    idle_seconds = float(cfg.get("idle_rollover_seconds", 21_600))
    idle_min_steps = int(cfg.get("idle_min_assistant_steps", 15))
    idle_min_tokens = int(cfg.get("idle_min_context_tokens", 60_000))
    cooldown_steps = int(cfg.get("cooldown_min_assistant_steps", 3))

    # Hard ceiling overrides cooldown and deferral (callback redirection keeps in-flight work safe).
    if eff_steps >= hard_steps:
        return RolloverEvaluation(action="pending", tier="hard", reason="hard_steps")
    if eff_tokens >= hard_tokens:
        return RolloverEvaluation(action="pending", tier="hard", reason="hard_context_tokens")
    if safe_ratio is not None and safe_ratio >= hard_ratio:
        return RolloverEvaluation(action="pending", tier="hard", reason="hard_context_watermark")

    # PM Guard #2: anti-oscillation cooldown for brand-new generations.
    if eff_steps < cooldown_steps:
        return RolloverEvaluation(action="none", reason="cooldown")

    soft_reason = ""
    if eff_steps >= soft_steps:
        soft_reason = "soft_steps"
    elif eff_user_turns >= soft_user_turns:
        soft_reason = "soft_user_turns"
    elif (
        eff_tokens >= soft_tokens
        or (safe_ratio is not None and safe_ratio >= soft_ratio)
    ):
        soft_reason = "context_watermark"
    elif (
        last_user_activity_at is not None
        and (now - float(last_user_activity_at)) >= idle_seconds
        and (eff_steps >= idle_min_steps or eff_tokens >= idle_min_tokens)
    ):
        soft_reason = "idle_boundary"

    if not soft_reason:
        return RolloverEvaluation(action="none")

    # PM Guard #3: defer soft/idle rollover while async jobs or pending decision cards remain active.
    if has_active_dispatches:
        return RolloverEvaluation(
            action="defer", tier="soft", reason=soft_reason, deferred_by="active_dispatch"
        )
    if has_pending_decisions:
        return RolloverEvaluation(
            action="defer", tier="soft", reason=soft_reason, deferred_by="pending_decision"
        )
    return RolloverEvaluation(action="pending", tier="soft", reason=soft_reason)


def _extract_channel_identity(
    conv_key: str, channel: str, reply_context: Mapping[str, Any] | None
) -> tuple[str, str, str]:
    """Extract ``(channel_instance_id, chat_id, chat_type)`` without mistaking multi-bot secret_profile for chat_type."""
    from frago.channel_outbound_guard import (
        derive_channel_and_target_from_conv_key,
        load_channels_from_config,
    )

    rc = reply_context if isinstance(reply_context, Mapping) else {}
    known = [
        str(c.get("name") or "").strip()
        for c in load_channels_from_config()
        if c.get("name")
    ]
    derived_ch, derived_target, derived_chat_type = (
        derive_channel_and_target_from_conv_key(conv_key, known_channels=known)
        if conv_key and ":" in conv_key
        else ("", "", "")
    )
    ch_id = str(channel or derived_ch or "channel").strip()
    chat_id = str(rc.get("chat_id") or derived_target or "").strip()
    chat_type = str(rc.get("chat_type") or derived_chat_type or "").strip()
    return ch_id, chat_id, chat_type


def _is_claim_based_kernel(agent_kernel: str) -> bool:
    return str(agent_kernel or "").strip().lower() in {"agy", "codex", "opencode"}


def _deterministic_session_id_for_slot(slot_key: str, agent_kernel: str) -> str | None:
    kernel = str(agent_kernel or "").strip().lower()
    if kernel == "coreagent":
        from frago.server.services.routing.channel_route_resolver import (
            core_session_id_for_conv,
        )

        return core_session_id_for_conv(slot_key)
    if kernel == "claude":
        from frago.agent_driver.drivers.claude import claude_session_uuid

        return claude_session_uuid(slot_key)
    return None


def _session_service_if_writable() -> Any | None:
    from frago.session.service import SessionOntologyService, can_write_ontology_store

    session_svc = SessionOntologyService()
    if not can_write_ontology_store(session_svc):
        return None
    return session_svc


def evaluate_post_turn_rollover(
    svc: Any,
    conv_key: str,
    *,
    session_id: str | None,
    slot_key: str | None,
    agent_kernel: str,
    channel: str,
    reply_context: Mapping[str, Any] | None = None,
    employee_id: str | None = None,
    now_ts: float | None = None,
) -> RolloverEvaluation | None:
    """Phase A：回合投递确认后同步真实水位并评估三轴策略（零提前拉起新代）。"""
    if not conv_key or conv_key == "__fallback__":
        return None
    session_svc = _session_service_if_writable()
    if session_svc is None:
        return None

    now = int(time.time() if now_ts is None else now_ts)
    clean_sid = str(session_id or "").strip()
    ch_id, chat_id, chat_type = _extract_channel_identity(conv_key, channel, reply_context)
    policy = load_rollover_policy(
        svc, channel=ch_id, conv_key=conv_key, employee_id=employee_id
    )

    watermark = None
    if clean_sid:
        with contextlib.suppress(Exception):
            watermark = session_svc.sync_session_watermark(
                clean_sid,
                agent_kernel=agent_kernel,
                conv_key=conv_key,
                slot_key=slot_key,
            )
    if watermark is None and clean_sid:
        rec = session_svc.get_session(clean_sid)
        if rec is not None:
            from frago.session.adapters.kernel_adapters import ContextWatermarkSnapshot

            ratio = (
                (rec.context_tokens / rec.context_window)
                if rec.context_window and rec.context_window > 0
                else None
            )
            watermark = ContextWatermarkSnapshot(
                user_turns=0,
                assistant_steps=rec.assistant_steps,
                tool_calls=rec.tool_calls,
                context_tokens=rec.context_tokens,
                context_window=rec.context_window,
                context_ratio=ratio,
                degraded=(rec.context_window is None),
            )

    has_active = check_active_dispatches_for_conv(clean_sid, conv_key)
    pending_decisions = list_pending_decisions_for_conv(conv_key)
    tracked_turns = int(svc._total_turns.get(conv_key, 0))
    ev = evaluate_rollover_policy(
        watermark=watermark,
        user_turns=tracked_turns,
        assistant_steps=int(getattr(watermark, "assistant_steps", 0) or 0),
        last_user_activity_at=float(now),
        now_ts=float(now),
        has_active_dispatches=has_active,
        has_pending_decisions=bool(pending_decisions),
        policy=policy,
    )

    if ev.action == "pending":
        reason_tag = f"{ev.tier}:{ev.reason}"
        session_svc.mark_channel_rollover_pending(
            conv_key,
            reason=reason_tag,
            active_session_id=clean_sid or None,
            channel_id=ch_id,
            chat_id=chat_id,
            chat_type=chat_type,
            agent_kernel=agent_kernel,
            last_user_activity_at=now,
        )
        logger.info(
            "Phase A marked rollover_pending (conv=%s, reason=%s, sid=%s)",
            conv_key,
            reason_tag,
            clean_sid or "-",
        )
    else:
        session_svc.record_channel_user_activity(
            conv_key,
            active_session_id=clean_sid or None,
            channel_id=ch_id,
            chat_id=chat_id,
            chat_type=chat_type,
            agent_kernel=agent_kernel,
            activity_ts=now,
            clear_pending_reason=False,
        )
    return ev


def _parse_pending_reason(raw_reason: str | None) -> tuple[str, str]:
    text = str(raw_reason or "").strip()
    if ":" in text:
        tier, detail = text.split(":", 1)
        t_clean = tier.strip().lower()
        if t_clean in {"soft", "hard", "manual"}:
            return t_clean, detail.strip() or t_clean
    if text.startswith("hard"):
        return "hard", text
    if text.startswith("manual"):
        return "manual", text
    return "soft", text or "soft_steps"


def prepare_pending_rollover_if_needed(
    svc: Any,
    conv_key: str,
    *,
    current_session_id: str | None,
    agent_kernel: str,
    channel: str,
    reply_context: Mapping[str, Any] | None = None,
    employee_id: str | None = None,
    manual_command: ExplicitRolloverCommand | None = None,
    now_ts: float | None = None,
) -> PreparedRollover | None:
    """Phase B step 1：判定并准备延迟切代，先落盘 ``SessionHandoffArtifact`` 并推进至 ``rolling_over``。"""
    if not conv_key or conv_key == "__fallback__":
        return None
    session_svc = _session_service_if_writable()
    if session_svc is None:
        return None

    from frago.server.services.routing.channel_route_resolver import (
        slot_key_for_generation,
    )
    from frago.server.services.workbench_handoff import compose_channel_handoff

    now = float(time.time() if now_ts is None else now_ts)
    ch_id, chat_id, chat_type = _extract_channel_identity(conv_key, channel, reply_context)
    row = session_svc.get_channel_conversation(conv_key)
    policy = load_rollover_policy(
        svc, channel=ch_id, conv_key=conv_key, employee_id=employee_id
    )

    state = str((row or {}).get("state") or "active")
    active_gen = max(1, int((row or {}).get("active_generation") or 1))
    old_slot = str((row or {}).get("slot_key") or slot_key_for_generation(conv_key, active_gen))
    from_sid = str(
        current_session_id
        or (row or {}).get("active_session_id")
        or old_slot
    ).strip()

    trigger_tier: str | None = None
    reason = ""
    carry_context = True

    if manual_command is not None:
        trigger_tier = "manual"
        reason = f"manual_{manual_command.kind}"
        carry_context = bool(manual_command.carry_context)
    elif state == "rolling_over":
        trigger_tier, reason = _parse_pending_reason((row or {}).get("rollover_reason"))
        if reason == "manual_new":
            carry_context = False
    elif state == "rollover_pending":
        trigger_tier, reason = _parse_pending_reason((row or {}).get("rollover_reason"))
    else:
        # Check axis 3 (long silence natural boundary) on arrival of new message.
        last_activity = (row or {}).get("last_user_activity_at")
        if last_activity is not None and policy.get("enabled", True):
            rec = session_svc.get_session(from_sid) if from_sid else None
            if rec is not None:
                from frago.session.adapters.kernel_adapters import ContextWatermarkSnapshot

                wm = ContextWatermarkSnapshot(
                    assistant_steps=rec.assistant_steps,
                    tool_calls=rec.tool_calls,
                    context_tokens=rec.context_tokens,
                    context_window=rec.context_window,
                    context_ratio=(
                        rec.context_tokens / rec.context_window
                        if rec.context_window and rec.context_window > 0
                        else None
                    ),
                    degraded=(rec.context_window is None),
                )
                idle_eval = evaluate_rollover_policy(
                    watermark=wm,
                    user_turns=0,
                    assistant_steps=rec.assistant_steps,
                    last_user_activity_at=float(last_activity),
                    now_ts=now,
                    has_active_dispatches=check_active_dispatches_for_conv(from_sid, conv_key),
                    has_pending_decisions=bool(list_pending_decisions_for_conv(conv_key)),
                    policy=policy,
                )
                if idle_eval.action == "pending":
                    trigger_tier = idle_eval.tier
                    reason = idle_eval.reason

    if trigger_tier is None:
        return None

    has_active = check_active_dispatches_for_conv(from_sid, conv_key)
    pending_decisions = list_pending_decisions_for_conv(conv_key)
    # Soft pending guard recheck (if a dispatch/decision appeared between Phase A and B, defer).
    if trigger_tier == "soft" and state != "rolling_over" and (has_active or pending_decisions):
        session_svc.record_channel_user_activity(
            conv_key,
            active_session_id=from_sid or None,
            channel_id=ch_id,
            chat_id=chat_id,
            chat_type=chat_type,
            agent_kernel=agent_kernel,
            activity_ts=int(now),
            clear_pending_reason=True,
        )
        return None

    next_gen = active_gen + 1
    new_slot = slot_key_for_generation(conv_key, next_gen)
    to_sid = _deterministic_session_id_for_slot(new_slot, agent_kernel)

    # Reuse already-persisted SessionHandoffArtifact on retry after previous launch failure (AC-6).
    reused_artifact = False
    artifact: dict[str, Any] | None = None
    if state == "rolling_over" and manual_command is None:
        for gen_row in session_svc.get_channel_conversation_generations(conv_key):
            if int(gen_row.get("generation") or 0) == next_gen:
                raw_art = gen_row.get("handoff_artifact_json")
                if isinstance(raw_art, str) and raw_art.strip():
                    with contextlib.suppress(json.JSONDecodeError, ValueError):
                        parsed = json.loads(raw_art)
                        if isinstance(parsed, dict):
                            artifact = parsed
                            carry_context = bool(gen_row.get("carry_handoff_context", 1))
                            reused_artifact = True
                break

    if artifact is None:
        max_chars = int(policy.get("handoff_artifact_max_chars", 12_000))
        artifact = compose_channel_handoff(
            from_sid,
            conv_key=conv_key,
            generation_from=active_gen,
            generation_to=next_gen,
            pending_decisions=pending_decisions,
            carry_context=carry_context,
            max_chars=max_chars,
        )

    session_svc.prepare_channel_rollover(
        conv_key=conv_key,
        from_session_id=from_sid,
        from_generation=active_gen,
        to_generation=next_gen,
        slot_key=new_slot,
        carry_handoff_context=carry_context,
        reason=reason,
        agent_kernel=agent_kernel,
        handoff_artifact=artifact,
        channel_id=ch_id,
        chat_id=chat_id,
        chat_type=chat_type,
    )
    return PreparedRollover(
        conv_key=conv_key,
        from_generation=active_gen,
        to_generation=next_gen,
        from_session_id=from_sid,
        to_session_id=to_sid,
        old_slot_key=old_slot,
        new_slot_key=new_slot,
        carry_context=carry_context,
        trigger_tier=trigger_tier,
        reason=reason,
        artifact=artifact,
        has_active_dispatches=has_active,
        has_pending_decisions=bool(pending_decisions),
        reused_artifact=reused_artifact,
    )


def commit_prepared_rollover(
    plan: PreparedRollover,
    *,
    actual_to_session_id: str | None,
    agent_kernel: str,
    channel: str,
    reply_context: Mapping[str, Any] | None = None,
    employee_id: str | None = None,
    cwd: str = "",
    binding_fingerprint: str | None = None,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Phase B step 2：新代启动成功（或裸指令完成）后通过 Ring 3 契约原子提交切代。"""
    session_svc = _session_service_if_writable()
    if session_svc is None:
        return None
    ch_id, chat_id, chat_type = _extract_channel_identity(plan.conv_key, channel, reply_context)
    eff_to_sid = (actual_to_session_id or plan.to_session_id or "").strip() or None
    if eff_to_sid == plan.new_slot_key and _is_claim_based_kernel(agent_kernel):
        eff_to_sid = None
    # Note: manual and hard rollovers explicitly pass active-dispatch/decision flags while
    # soft rollovers were already gated in prepare_pending_rollover_if_needed.
    return session_svc.rollover_channel_session(
        conv_key=plan.conv_key,
        from_session_id=plan.from_session_id,
        from_generation=plan.from_generation,
        to_generation=plan.to_generation,
        slot_key=plan.new_slot_key,
        carry_handoff_context=plan.carry_context,
        reason=plan.reason,
        trigger_tier=plan.trigger_tier,
        old_turn_drained=True,
        has_active_dispatches=plan.has_active_dispatches,
        has_pending_decisions=plan.has_pending_decisions,
        channel_id=ch_id,
        chat_id=chat_id,
        chat_type=chat_type,
        agent_kernel=agent_kernel,
        employee_id=employee_id,
        cwd=cwd,
        binding_fingerprint=binding_fingerprint,
        to_session_id=eff_to_sid,
        handoff_artifact=plan.artifact,
        handoff_artifact_chars=int(plan.artifact.get("char_count") or 0),
        llm_calls=0,
        last_user_activity_at=int(time.time() if now_ts is None else now_ts),
    )


async def compact_tmux_session(
    svc: Any, thread_id: str | None, fallback_key: str
) -> None:
    """旧 token-rotation 入口收口：严禁对不支持内核（尤其 agy/codex/opencode）盲敲 ``/compact``。"""
    is_fallback = thread_id is None
    tag = f"thread={thread_id}" if thread_id else "fallback"
    session_key = thread_id or fallback_key
    count = svc._fallback_rotation_count if is_fallback else svc._rotation_count.get(thread_id, 0)
    runner = svc._get_pa_tmux_runner()

    meta = getattr(svc, "_conv_session_meta", {}).get(session_key)
    if meta is None and hasattr(runner, "session_meta"):
        meta = runner.session_meta(session_key)
    session = runner.session(session_key) if hasattr(runner, "session") else None
    kernel = str(
        (meta or {}).get("agent_kernel")
        or getattr(getattr(session, "driver", None), "agent_type", None)
        or getattr(runner, "_agent_type", None)
        or ""
    ).strip().lower()
    is_coreagent = kernel == "coreagent" or session_key in getattr(runner, "_coreagent_keys", ())

    if is_coreagent:
        if not await asyncio.to_thread(svc._is_truly_idle, session_key):
            logger.warning("PA compact (%s): coreagent session busy, skipping rotation", tag)
            return
        logger.info("PA compact (%s, rotation_count=%d): evicting coreagent session for clean rotation", tag, count)
        if hasattr(runner, "evict"):
            await asyncio.to_thread(runner.evict, session_key)
        svc._reset_rotation_counters(thread_id, count)
        return

    # WP-2 死红线：彻底移除对 agy/codex/opencode 等不支持内核盲发 /compact，
    # 改为标记 rollover_pending（供下条入站消息走零 LLM 延迟切代）。
    if kernel != "claude":
        logger.info(
            "PA compact (%s, kernel=%s): refusing blind /compact; deferring to channel rollover",
            tag,
            kernel or "unknown",
        )
        if thread_id:
            session_svc = _session_service_if_writable()
            if session_svc is not None:
                route_cache = (getattr(svc, "_conv_route_cache", None) or {}).get(thread_id) or {}
                ch = str(route_cache.get("channel") or "").strip()
                rc = route_cache.get("reply_context") or {}
                ch_id, chat_id, chat_type = _extract_channel_identity(thread_id, ch, rc)
                sid = str((meta or {}).get("session_id") or "").strip() or None
                session_svc.mark_channel_rollover_pending(
                    thread_id,
                    reason="soft:rotation_redirected",
                    active_session_id=sid,
                    channel_id=ch_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    agent_kernel=kernel,
                )
        svc._reset_rotation_counters(thread_id, count)
        return

    # claude 兼容旧单测/路径：仅在确认真空闲且无活跃渠道切代时执行。
    if session is None:
        logger.info("PA compact (%s): no live session, resetting counters only", tag)
        svc._reset_rotation_counters(thread_id, count)
        return

    await svc._wait_until_truly_idle(session_key)
    if not await asyncio.to_thread(svc._is_truly_idle, session_key):
        logger.warning(
            "PA compact (%s): session not truly idle within window, skipping this compact", tag
        )
        return

    if thread_id:
        svc._compacting_convs.add(thread_id)
    try:
        sent = await asyncio.to_thread(runner.compact, session_key)
        if not sent:
            return
        await svc._wait_until_truly_idle(session_key)
        try:
            svc._seed_marker(thread_id, force_anchor_tail=True)
        except TypeError:
            svc._seed_marker(thread_id)
        svc._watch_mtime.pop(session_key, None)
    finally:
        if thread_id:
            svc._compacting_convs.discard(thread_id)

    svc._reset_rotation_counters(thread_id, count)


def reset_rotation_counters(svc: Any, thread_id: str | None, count: int) -> None:
    """复位该 conv 的 token/轮次计数并 rotation_count+1（compact / rotation 共用）。"""
    if thread_id is None:
        svc._fallback_total_turns = 0
        svc._fallback_accumulated_tokens = 0
        svc._fallback_rotation_count = count + 1
    else:
        svc._total_turns[thread_id] = 0
        svc._accumulated_tokens[thread_id] = 0
        svc._rotation_count[thread_id] = count + 1


async def rotate_tmux_session(
    svc: Any, thread_id: str | None, fallback_key: str
) -> None:
    """Rotate a resident-tmux PA session: evict it and reset that key's counters."""
    is_fallback = thread_id is None
    tag = f"thread={thread_id}" if thread_id else "fallback"
    session_key = thread_id or fallback_key
    count = svc._fallback_rotation_count if is_fallback else svc._rotation_count.get(thread_id, 0)
    logger.info("PA tmux session rotation (%s, rotation_count=%d)", tag, count)
    try:
        svc._get_pa_tmux_runner().evict(session_key)
    except Exception:
        logger.debug("PA tmux evict error for %s", tag, exc_info=True)
    if thread_id:
        pa_watcher.pop_conv_markers(svc, thread_id)
        svc._watch_mtime.pop(thread_id, None)
    reset_rotation_counters(svc, thread_id, count)


def should_rotate(
    svc: Any,
    thread_id: str | None,
    turn_threshold: int | None,
    token_threshold: int,
) -> bool:
    """Check if legacy token/turn counters crossed the fallback threshold."""
    if thread_id is None:
        turns = svc._fallback_total_turns
        tokens = svc._fallback_accumulated_tokens
    else:
        turns = svc._total_turns.get(thread_id, 0)
        tokens = svc._accumulated_tokens.get(thread_id, 0)
    if turn_threshold is not None and turns >= turn_threshold:
        return True
    return tokens >= token_threshold
