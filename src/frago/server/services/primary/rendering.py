"""PA 队列消息 → prompt 文本的渲染（Phase 4 抽出）。

从 primary_agent_service.py 搬来：`format_queue_messages` 把一批队列消息渲染成喂给 PA 的
单块文本。它唯一的状态写入是 `svc._schedule_msg_map`（scheduled_task 的 msg_id→schedule_id
映射），故接 `svc` 首参；其余全是 msg dict + 模板。行为与原 _format_queue_messages 逐字一致。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from frago.server.services.channel_policy import (
    get_channel_policy,
    resolve_active_decision_doc_binding,
    resolve_channel_reply_style,
    resolve_pinned_doc_binding,
)
from frago.server.services.pa_prompts import (
    PA_AGENT_COMPLETED_TEMPLATE,
    PA_AGENT_FAILED_TEMPLATE,
    PA_MERGED_MESSAGES_TEMPLATE,
    PA_MESSAGE_TEMPLATE,
    PA_QUEUE_FEISHU_CHAT_CONTEXT_TEMPLATE,
    PA_QUEUE_FEISHU_GROUP_AT_RULE_GENERIC_TEMPLATE,
    PA_QUEUE_FEISHU_GROUP_AT_RULE_WITH_SENDER_TEMPLATE,
    PA_QUEUE_FEISHU_GROUP_ROSTER_FALLBACK_TEMPLATE,
    PA_QUEUE_FEISHU_GROUP_ROSTER_HEADER_TEMPLATE,
    PA_QUEUE_FEISHU_P2P_CONTEXT_TEMPLATE,
    PA_QUEUE_GROUP_LINE_TEMPLATE,
    PA_QUEUE_LAST_STATUS_LINE_TEMPLATE,
    PA_QUEUE_LOGS_SECTION_TEMPLATE,
    PA_QUEUE_OUTPUTS_LINE_TEMPLATE,
    PA_QUEUE_PARAMS_LINE_TEMPLATE,
    PA_QUEUE_RECIPE_LINE_TEMPLATE,
    PA_QUEUE_RECOVERED_NOTE,
    PA_QUEUE_TIME_HEADER_TEMPLATE,
    PA_QUEUE_UNKNOWN_FALLBACK_TEMPLATE,
    PA_RECOVERED_FAILED_TASK_TEMPLATE,
    PA_REPLY_FAILED_TEMPLATE,
    PA_SCHEDULED_TASK_TEMPLATE,
    build_pa_queue_feishu_reply_guide,
)

_RAW_FEISHU_ID_PREFIXES = ("ou_", "on_", "oc_", "om_", "cli_")


def _clean_feishu_display_name(raw_name: Any) -> str:
    """Return human-readable Feishu name or empty string (never leak raw ID as name)."""
    name = str(raw_name or "").strip()
    if not name or any(name.startswith(p) for p in _RAW_FEISHU_ID_PREFIXES):
        return ""
    return name


def _format_feishu_group_roster_lines(
    feishu_user_msgs: list[dict[str, Any]],
    *,
    max_entries: int = 50,
) -> list[str]:
    """Build batch-top deduplicated ``[本群成员]`` header lines (one per unique group chat_id)."""
    by_chat: dict[str, dict[str, Any]] = {}
    chat_order: list[str] = []

    for msg in feishu_user_msgs:
        rc = msg.get("reply_context") or {}
        chat_id = str(rc.get("chat_id") or "").strip()
        chat_type = str(rc.get("chat_type") or "").strip().lower()
        if not chat_id or chat_type == "p2p":
            continue
        chat_name = str(rc.get("chat_name") or "").strip() or chat_id
        if chat_id not in by_chat:
            by_chat[chat_id] = {
                "chat_name": chat_name,
                "members": {},
                "order": [],
                "total": 0,
            }
            chat_order.append(chat_id)
        bucket = by_chat[chat_id]
        if chat_name and bucket["chat_name"] == chat_id:
            bucket["chat_name"] = chat_name
        raw_total = rc.get("chat_member_total")
        if isinstance(raw_total, int) and raw_total > bucket["total"]:
            bucket["total"] = raw_total

        raw_members = rc.get("chat_members")
        if isinstance(raw_members, list):
            for entry in raw_members:
                if not isinstance(entry, dict):
                    continue
                oid = str(entry.get("open_id") or entry.get("member_id") or "").strip()
                if not oid:
                    continue
                mname = _clean_feishu_display_name(entry.get("name"))
                role = str(entry.get("role") or "member").strip().lower()
                if role not in ("member", "bot"):
                    role = "member"
                existing = bucket["members"].get(oid)
                if existing is None:
                    bucket["members"][oid] = {"open_id": oid, "name": mname, "role": role}
                    bucket["order"].append(oid)
                else:
                    if mname and not existing["name"]:
                        existing["name"] = mname
                    if role == "bot":
                        existing["role"] = "bot"

        # Ensure current message sender is always visible in the batch roster even if API degraded
        sender_oid = str(rc.get("open_id") or rc.get("sender_id") or "").strip()
        sender_name = _clean_feishu_display_name(rc.get("sender_name"))
        if sender_oid:
            existing = bucket["members"].get(sender_oid)
            if existing is None:
                bucket["members"][sender_oid] = {
                    "open_id": sender_oid,
                    "name": sender_name,
                    "role": "member",
                }
                bucket["order"].append(sender_oid)
            elif sender_name and not existing["name"]:
                existing["name"] = sender_name

    lines: list[str] = []
    cap = max(1, int(max_entries))
    for cid in chat_order:
        bucket = by_chat[cid]
        members_list = [bucket["members"][oid] for oid in bucket["order"]]
        if not members_list:
            lines.append(
                PA_QUEUE_FEISHU_GROUP_ROSTER_FALLBACK_TEMPLATE.format(
                    chat_name=bucket["chat_name"],
                )
            )
            continue

        total = max(int(bucket["total"] or 0), len(members_list))
        shown = members_list[:cap]
        formatted_items: list[str] = []
        for item in shown:
            label = item["name"] or "未获取姓名"
            role_tag = " [机器人]" if item["role"] == "bot" else ""
            formatted_items.append(f"{label}{role_tag} (open_id: {item['open_id']})")
        members_text = "、".join(formatted_items)
        if total > len(shown):
            summary = f"展示前 {len(shown)} 位，共 {total} 人"
            members_text = f"{members_text} 等"
        else:
            summary = f"共 {total} 人"
        lines.append(
            PA_QUEUE_FEISHU_GROUP_ROSTER_HEADER_TEMPLATE.format(
                chat_name=bucket["chat_name"],
                summary=summary,
                members_text=members_text,
            )
        )
    return lines


def format_logs_section(recent_logs: list[str]) -> str:
    """Format recent log lines into PA_QUEUE_LOGS_SECTION_TEMPLATE body."""
    if not recent_logs:
        return ""
    body = "\n".join(f"  {line}" for line in recent_logs)
    return PA_QUEUE_LOGS_SECTION_TEMPLATE.format(logs_body=body)


def format_queue_messages(svc: Any, messages: list[dict[str, Any]]) -> str:
    """Format a batch of queued messages into a single text block for PA.

    svc 仅用于写 scheduled_task 的 ``_schedule_msg_map``（保持原副作用）。
    """
    now = datetime.now()
    msg_parts: list[str] = []
    msg_parts.append(PA_QUEUE_TIME_HEADER_TEMPLATE.format(
        current_time=now.strftime("%Y-%m-%d %H:%M:%S"),
    ))

    feishu_user_msgs = [
        m
        for m in messages
        if isinstance(m, dict)
        and m.get("type") == "user_message"
        and (
            str(m.get("channel") or "").strip().lower() == "feishu"
            or str(m.get("channel") or "").strip().lower().startswith("feishu")
        )
    ]
    if feishu_user_msgs:
        first_feishu = feishu_user_msgs[0]
        first_ctx = first_feishu.get("reply_context") or {}
        first_chat_id = str(first_ctx.get("chat_id") or "").strip() or None
        pinned_url = str(first_ctx.get("pinned_doc_url") or "").strip() or None
        pinned_title = str(first_ctx.get("pinned_doc_title") or "").strip() or None
        if not pinned_url:
            binding_doc = resolve_pinned_doc_binding(
                str(first_feishu.get("channel") or "feishu"),
                first_chat_id,
            )
            if binding_doc:
                pinned_url = str(binding_doc.get("pinned_doc_url") or "").strip() or None
                pinned_title = str(binding_doc.get("pinned_doc_title") or "").strip() or None
        first_ch_name = str(first_feishu.get("channel") or "feishu")
        active_dec_url = str(first_ctx.get("active_decision_doc_url") or "").strip() or None
        active_dec_title = str(first_ctx.get("active_decision_doc_title") or "").strip() or None
        if not active_dec_url and first_chat_id:
            dec_doc = resolve_active_decision_doc_binding(
                first_ch_name,
                first_chat_id,
            )
            if dec_doc:
                active_dec_url = str(dec_doc.get("doc_url") or "").strip() or None
                active_dec_title = str(dec_doc.get("title") or "").strip() or None
        first_emp_id = str(first_feishu.get("employee_id") or "").strip() or None
        explicit_style = str(first_feishu.get("reply_style") or "").strip() or None
        eff_style = resolve_channel_reply_style(
            first_ch_name,
            employee_id=first_emp_id,
            explicit_style=explicit_style,
        )
        msg_parts.append("")
        msg_parts.append(
            build_pa_queue_feishu_reply_guide(
                pinned_doc_url=pinned_url,
                pinned_doc_title=pinned_title,
                active_decision_doc_url=active_dec_url,
                active_decision_doc_title=active_dec_title,
                channel=first_ch_name,
                reply_style=eff_style,
            )
        )
        feishu_pol = get_channel_policy(first_ch_name).format_policy
        if feishu_pol.group_context_enabled_for(first_ch_name) and feishu_pol.group_inject_roster:
            roster_lines = _format_feishu_group_roster_lines(
                feishu_user_msgs,
                max_entries=feishu_pol.group_roster_max_entries,
            )
            if roster_lines:
                msg_parts.append("\n".join(roster_lines))

    for msg in messages:
        msg_type = msg.get("type", "unknown")
        msg_parts.append("")

        if msg_type == "user_message":
            recovered_note = PA_QUEUE_RECOVERED_NOTE if msg.get("_recovered") else ""
            channel_name = str(msg.get("channel", "?"))
            reply_ctx = msg.get("reply_context") or {}
            chat_id = str(reply_ctx.get("chat_id") or "").strip()
            chat_name = str(reply_ctx.get("chat_name") or "").strip()
            chat_type = str(reply_ctx.get("chat_type") or "").strip().lower()
            secret_profile = str(reply_ctx.get("secret_profile") or "").strip()
            sender_open_id = str(
                reply_ctx.get("open_id") or reply_ctx.get("sender_id") or ""
            ).strip()

            is_feishu = channel_name.lower() == "feishu" or channel_name.lower().startswith("feishu")
            if is_feishu and chat_id:
                display_name = chat_name or chat_id
                fetch_params: dict[str, Any] = {
                    "mode": "read_group_messages",
                    "chat_id": chat_id,
                    "page_size": 20,
                    "max_pages_per_chat": 1,
                    "save_snapshot": False,
                }
                if secret_profile:
                    fetch_params["secret_profile"] = secret_profile
                sender_part = f" | sender_open_id: {sender_open_id}" if sender_open_id else ""
                profile_part = f" | secret_profile: {secret_profile}" if secret_profile else ""
                if chat_type == "p2p":
                    group_line = PA_QUEUE_FEISHU_P2P_CONTEXT_TEMPLATE.format(
                        chat_name=display_name,
                        chat_id=chat_id,
                        sender_part=sender_part,
                        profile_part=profile_part,
                        fetch_params_json=json.dumps(fetch_params, ensure_ascii=False, separators=(",", ":")),
                    )
                else:
                    msg_pol = get_channel_policy(channel_name).format_policy
                    group_ctx_on = msg_pol.group_context_enabled_for(channel_name)
                    sender_name = _clean_feishu_display_name(reply_ctx.get("sender_name"))
                    sender_line = ""
                    if group_ctx_on and msg_pol.group_inject_sender_identity:
                        if sender_name and sender_open_id:
                            sender_line = f"[当前说话人] {sender_name} (open_id: {sender_open_id})\n"
                        elif sender_open_id:
                            sender_line = f"[当前说话人] 未获取姓名 (open_id: {sender_open_id})\n"
                        else:
                            sender_line = "[当前说话人] 未知说话人\n"
                    group_at_rule_line = ""
                    if group_ctx_on and msg_pol.group_require_at_sender:
                        if sender_open_id:
                            group_at_rule_line = PA_QUEUE_FEISHU_GROUP_AT_RULE_WITH_SENDER_TEMPLATE.format(
                                sender_open_id=sender_open_id,
                                sender_label=sender_name or "对方",
                            )
                        else:
                            group_at_rule_line = PA_QUEUE_FEISHU_GROUP_AT_RULE_GENERIC_TEMPLATE
                    group_line = PA_QUEUE_FEISHU_CHAT_CONTEXT_TEMPLATE.format(
                        chat_name=display_name,
                        chat_id=chat_id,
                        profile_part=profile_part,
                        sender_line=sender_line,
                        group_at_rule_line=group_at_rule_line,
                        fetch_params_json=json.dumps(fetch_params, ensure_ascii=False, separators=(",", ":")),
                    )
            else:
                group_line = (
                    PA_QUEUE_GROUP_LINE_TEMPLATE.format(chat_name=chat_name)
                    if chat_name else ""
                )

            decision_pid = str(msg.get("decision_proposal_id") or "").strip()
            if decision_pid:
                card_parts = [f"编号: {decision_pid}"]
                decision_q = str(msg.get("decision_question") or "").strip()
                if decision_q:
                    card_parts.append(f"问题: {decision_q}")
                decision_op = str(msg.get("decision_operator") or "").strip()
                if decision_op:
                    card_parts.append(f"提交人: {decision_op}")
                card_line = f"[对应决策卡] {' | '.join(card_parts)}\n"
                group_line = f"{group_line}{card_line}" if group_line else card_line

            msg_parts.append(PA_MESSAGE_TEMPLATE.format(
                channel=channel_name,
                channel_message_id=msg.get("channel_message_id", msg.get("msg_id", "?")),
                prompt=msg.get("prompt", ""),
                group_line=group_line,
                received_at=msg.get("received_at") or "unknown",
            ) + recovered_note)

        elif msg_type == "agent_completed":
            outputs = msg.get("output_files", [])
            outputs_section = (
                PA_QUEUE_OUTPUTS_LINE_TEMPLATE.format(outputs_list=", ".join(outputs))
                if outputs else ""
            )
            logs_section = format_logs_section(msg.get("recent_logs", []))

            msg_parts.append(PA_AGENT_COMPLETED_TEMPLATE.format(
                task_id=msg.get("task_id", "?"),
                channel=msg.get("channel", "?"),
                run_id=msg.get("run_id", "?"),
                session_id=msg.get("session_id", "?"),
                result_summary=msg.get("result_summary", "(无)"),
                outputs_section=outputs_section,
                recent_logs_section=logs_section,
                event_at=msg.get("event_at") or "unknown",
            ))

        elif msg_type == "agent_failed":
            logs_section = format_logs_section(msg.get("recent_logs", []))

            msg_parts.append(PA_AGENT_FAILED_TEMPLATE.format(
                task_id=msg.get("task_id", "?"),
                channel=msg.get("channel", "?"),
                run_id=msg.get("run_id", "?"),
                session_id=msg.get("session_id", "?"),
                result_summary=msg.get("result_summary", "(无)"),
                recent_logs_section=logs_section,
                event_at=msg.get("event_at") or "unknown",
            ))

        elif msg_type == "scheduled_task":
            recipe = msg.get("recipe")
            recipe_line = (
                PA_QUEUE_RECIPE_LINE_TEMPLATE.format(recipe=recipe)
                if recipe else ""
            )
            params = msg.get("params") or {}
            params_line = (
                PA_QUEUE_PARAMS_LINE_TEMPLATE.format(
                    params_json=json.dumps(params, ensure_ascii=False)
                )
                if params else ""
            )
            last_status = msg.get("last_status")
            last_status_line = (
                PA_QUEUE_LAST_STATUS_LINE_TEMPLATE.format(last_status=last_status)
                if last_status else ""
            )
            msg_channel = msg.get("channel", "schedule")
            msg_parts.append(PA_SCHEDULED_TASK_TEMPLATE.format(
                msg_id=msg.get("msg_id", "?"),
                channel=msg_channel,
                schedule_id=msg.get("schedule_id", "?"),
                schedule_name=msg.get("schedule_name", "?"),
                prompt=msg.get("prompt", ""),
                recipe_line=recipe_line,
                params_line=params_line,
                last_status_line=last_status_line,
                run_count=msg.get("run_count", 0),
                fired_at=msg.get("triggered_at") or "unknown",
            ))
            # Phase finish: scheduled_task reply_context is now carried inline on
            # board.Source (ingest_scheduled writes it through Ingestor) and on the
            # queue dict above. No separate cache_message shim needed.
            if msg.get("msg_id") and msg.get("schedule_id"):
                svc._schedule_msg_map[msg["msg_id"]] = msg["schedule_id"]

        elif msg_type == "schedule_notice":
            schedule_id = msg.get("schedule_id", "?")
            schedule_name = msg.get("schedule_name") or schedule_id
            notice_text = msg.get("prompt", "")
            msg_parts.append(
                f"[定时任务通知] schedule={schedule_name} ({schedule_id})\n"
                f"{notice_text}"
            )

        elif msg_type in ("reply_failed", "task_failed"):
            if msg.get("content"):
                msg_parts.append(msg["content"])
            else:
                base_block = PA_REPLY_FAILED_TEMPLATE.format(
                    task_id=msg.get("task_id", "?"),
                    channel=msg.get("channel", "?"),
                    error=msg.get("error", "unknown"),
                    reply_text=msg.get("reply_text", msg.get("original_text", "")),
                )
                extra_lines: list[str] = []
                if "text_delivered" in msg:
                    extra_lines.append(
                        f"正文状态: {'已送达（切勿重复发送正文）' if msg.get('text_delivered') else '未送达'}"
                    )
                sent_atts = msg.get("sent_attachments") or []
                if sent_atts:
                    sent_desc = ", ".join(
                        str(a.get("path") or a.get("resolved_path") or "?")
                        for a in sent_atts
                        if isinstance(a, dict)
                    )
                    extra_lines.append(f"已成功发送的附件（切勿重发）: {sent_desc}")
                failed_atts = msg.get("failed_attachments") or []
                if failed_atts:
                    extra_lines.append("失败附件明细:")
                    for a in failed_atts:
                        if isinstance(a, dict):
                            extra_lines.append(
                                f"  - [{a.get('kind', 'file')}] {a.get('path', '?')}: {a.get('error', 'unknown')}"
                            )
                skipped_atts = msg.get("skipped_attachments") or []
                if skipped_atts:
                    extra_lines.append("未尝试发送的附件:")
                    for a in skipped_atts:
                        if isinstance(a, dict):
                            extra_lines.append(
                                f"  - [{a.get('kind', 'file')}] {a.get('path', '?')}: {a.get('error', '')}"
                            )
                if msg.get("allow_cross_group_attachments") is False:
                    extra_lines.append(
                        "⚠️ 此为无会话归属的系统投递告警：严禁跨群静默代发业务附件。"
                    )
                if extra_lines:
                    msg_parts.append(base_block + "\n" + "\n".join(extra_lines))
                else:
                    msg_parts.append(base_block)

        elif msg_type == "recovered_failed_task":
            msg_parts.append(PA_RECOVERED_FAILED_TASK_TEMPLATE.format(
                task_id=msg.get("task_id", "?"),
                channel=msg.get("channel", "?"),
                original_error=msg.get("original_error", "unknown"),
                original_prompt=msg.get("original_prompt", ""),
            ))

        elif msg_type == "worker_done":
            # Phase 3: worker(frago agent start 起的 sub-agent)完成重入。带 conv
            # 归属 + 结果摘要，PA 读完组织最终回复。无专用模板，用简洁自然语言块。
            status = msg.get("status", "completed")
            summary = msg.get("result_summary") or msg.get("summary") or "(无摘要)"
            outputs = msg.get("output_files") or []
            outputs_line = f"\n输出文件: {', '.join(outputs)}" if outputs else ""
            msg_parts.append(
                f"[worker 完成] agent_type={msg.get('agent_type', '?')} "
                f"status={status} worker={msg.get('worker_id', '?')}\n"
                f"结果摘要:\n{summary}{outputs_line}\n"
                f"（这是你之前派出去的 worker 跑完后的回传，读完组织最终回复给用户。）"
            )

        elif msg_type == "resume_failed":
            from frago.server.services.pa_prompts import (
                PA_RESUME_FAILED_TEMPLATE,
            )
            msg_parts.append(PA_RESUME_FAILED_TEMPLATE.format(
                task_id=msg.get("task_id", "?"),
                reason=msg.get("reason", "unknown"),
                detail=msg.get("detail", "") or f"(original prompt: {msg.get('original_prompt', '')[:200]})",
            ))

        elif msg_type == "run_failed":
            from frago.server.services.pa_prompts import (
                PA_RUN_FAILED_TEMPLATE,
            )
            msg_parts.append(PA_RUN_FAILED_TEMPLATE.format(
                msg_id=msg.get("msg_id", "-") or "-",
                task_id=msg.get("task_id", "-") or "-",
                reason=msg.get("reason", "unknown"),
                detail=msg.get("detail", ""),
            ))

        else:
            msg_parts.append(PA_QUEUE_UNKNOWN_FALLBACK_TEMPLATE.format(
                msg_type=msg_type,
                msg_json=json.dumps(msg, ensure_ascii=False, default=str),
            ))

    return PA_MERGED_MESSAGES_TEMPLATE.format(
        count=len(messages),
        messages_body="\n".join(msg_parts),
    )
