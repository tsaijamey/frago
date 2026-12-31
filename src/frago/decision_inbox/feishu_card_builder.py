"""飞书 Card JSON 2.0 决策卡与冻结卡唯一权威构建器（受本体 ChannelRenderingCapability 治理）。

本模块收口全部飞书决策卡（待决态、带倒计时态、取消倒计时后的待决还原态、离线超窗退让待决态）
以及全部四类终态冻结卡（人手提交绿卡、倒计时自动选青绿卡、已失效灰卡、已驳回灰卡），确保：
1. 满宽布局：待决卡与冻结卡统一启用 ``wide_screen_mode=True`` 与 ``width_mode="fill"``，全部按钮显式 ``width="fill"``；
2. 方案 3A 窄屏防截断：三档前缀（不可撤回 ``⚠`` / 推荐 ``★`` / 普通无前缀）、``KEY == label`` 自动去重、
   按本体 ``decision_button_max_display_units``（默认 32 显示单位）收敛按钮文案、正文保留完整折行说明；
3. 冻结卡抬头恒为状态结论，原问题非空时下沉至正文首行（``**原问题**：<原标题>``），严禁露出 ``WebUI``
   工程词、``【answer】`` 协议前缀或飞书内部 ``open_id``；
4. 供 ``channel_card_coordinator``（回调响应 ``card_override``、主动 ``patch_card``、倒计时阶梯刷新）
   统一调用，与随包 ``feishu_send_message`` / ``feishu_stream_messages`` 保持单一真源零漂移。
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from datetime import datetime
from typing import Any

from frago.ontology.introspection import OntologyIntrospector, load_ontology_schema

MAX_CARD_JSON_BYTES = 28 * 1024
VALID_DECISION_CARD_TYPES = (
    "single-choice",
    "multi-choice",
    "text-answer",
    "choice-and-text",
)

# 飞书内部标识与协议前缀清洗正则（确保冻结卡面向人类自然呈现）
_ANSWER_PREFIX_RE = re.compile(r"^\s*【answer】\s*")
_OPEN_ID_RE = re.compile(r"\bou_[0-9a-zA-Z]{8,}\b")


def load_feishu_decision_card_limits() -> dict[str, Any]:
    """从 ``frago.json`` 唯一真源读取飞书决策卡排版与倒计时刷新能力参数。"""
    defaults: dict[str, Any] = {
        "decision_card_width_mode": "fill",
        "decision_button_width": "fill",
        "decision_button_max_display_units": 32,
        "supports_native_countdown": False,
        "supports_local_datetime_tag": True,
        "countdown_patch_milestones_seconds": (60, 30, 10),
        "countdown_patch_min_interval_seconds": 10,
    }
    try:
        schema = load_ontology_schema(include_user_overlay=False)
        insp = OntologyIntrospector(schema)
        cap_cls = insp.get_domain_class("ChannelRenderingCapability") or {}
        feishu = (cap_cls.get("channel_profiles") or {}).get("feishu") or {}
        if isinstance(feishu, dict):
            defaults["decision_card_width_mode"] = str(
                feishu.get("decision_card_width_mode") or "fill"
            )
            defaults["decision_button_width"] = str(
                feishu.get("decision_button_width") or "fill"
            )
            defaults["decision_button_max_display_units"] = int(
                feishu.get("decision_button_max_display_units", 32)
            )
            defaults["supports_native_countdown"] = bool(
                feishu.get("supports_native_countdown", False)
            )
            defaults["supports_local_datetime_tag"] = bool(
                feishu.get("supports_local_datetime_tag", True)
            )
            raw_ms = feishu.get("countdown_patch_milestones_seconds")
            if isinstance(raw_ms, list) and raw_ms:
                defaults["countdown_patch_milestones_seconds"] = tuple(
                    int(x) for x in raw_ms
                )
            defaults["countdown_patch_min_interval_seconds"] = int(
                feishu.get("countdown_patch_min_interval_seconds", 10)
            )
    except Exception:
        pass
    return defaults


def char_display_units(ch: str) -> int:
    """单字符视觉宽度单位：全角/宽字符/CJK/Emoji/符号记 2 单位，ASCII 半角记 1 单位。"""
    if not ch:
        return 0
    cp = ord(ch)
    if cp < 128:
        return 1
    eaw = unicodedata.east_asian_width(ch)
    if eaw in ("W", "F", "A"):
        return 2
    if cp >= 0x2600:
        return 2
    return 1


def display_units(text: str) -> int:
    """计算字符串视觉显示宽度单位总数。"""
    return sum(char_display_units(ch) for ch in str(text or ""))


def truncate_display_units(text: str, max_units: int = 32) -> str:
    """按视觉显示宽度收敛文案，超限时保留前缀并补 ``…``（确保结果恒 <= ``max_units``）。"""
    s = str(text or "").strip()
    if max_units <= 0 or not s:
        return ""
    if display_units(s) <= max_units:
        return s
    ellipsis = "…"
    ell_u = char_display_units(ellipsis)
    budget = max(0, max_units - ell_u)
    out: list[str] = []
    used = 0
    for ch in s:
        u = char_display_units(ch)
        if used + u > budget:
            break
        out.append(ch)
        used += u
    return "".join(out).rstrip() + ellipsis


def format_option_core(key: str, label: str) -> str:
    """格式化 ``KEY · <短名>``，并在 ``KEY == label`` 时自动去重（不拼成 ``A · A``）。"""
    k = str(key or "").strip()
    lbl = str(label or "").strip()
    if k and lbl:
        if k == lbl:
            return k
        return f"{k} · {lbl}"
    return k or lbl


def format_option_button_text(
    opt: dict[str, Any],
    *,
    max_units: int | None = None,
) -> str:
    """按方案 3A 构造满宽按钮文案（三档前缀 + ``KEY == label`` 去重 + 视觉宽度收敛）。"""
    if max_units is None:
        max_units = int(load_feishu_decision_card_limits()["decision_button_max_display_units"])
    key = str(opt.get("key") or "").strip()
    label = str(opt.get("label") or key).strip()
    irreversible = opt.get("reversible") is False
    recommended = bool(opt.get("recommended"))

    if irreversible:
        prefix = "⚠ "
    elif recommended:
        prefix = "★ "
    else:
        prefix = ""

    if not key or key == label:
        return truncate_display_units(f"{prefix}{key or label}", max_units)

    head = f"{prefix}{key} · "
    full = f"{head}{label}"
    if display_units(full) <= max_units:
        return full

    head_u = display_units(head)
    rem_budget = max_units - head_u
    if rem_budget <= char_display_units("…"):
        return truncate_display_units(full, max_units)
    return head + truncate_display_units(label, rem_budget)


def format_dropdown_option_text(opt: dict[str, Any], *, max_units: int = 80) -> str:
    """下拉选择框项文案：去 ``[推荐]`` 方括号，统一用 ``⚠ `` / ``★ `` 前缀并去重 ``KEY == label``。"""
    return format_option_button_text(opt, max_units=max_units)


def format_remaining_phrase_zh(remaining_seconds: float) -> str:
    """将剩余秒数转为自然口语提示（如「约 3 分钟」「约 1 分钟」「约 30 秒」「最后 10 秒」）。"""
    sec = max(0.0, float(remaining_seconds))
    if sec >= 3570:
        hours = int(round(sec / 3600.0))
        return f"约 {max(1, hours)} 小时"
    if sec > 90:
        mins = int(round(sec / 60.0))
        return f"约 {max(2, mins)} 分钟"
    if sec > 45:
        return "约 1 分钟"
    if sec > 15:
        rounded = max(20, int(round(sec / 10.0) * 10))
        return f"约 {rounded} 秒"
    return f"最后 {max(1, int(round(sec)))} 秒"


def _truncate_chars(text: str, limit: int) -> str:
    s = str(text or "").strip()
    if limit <= 0 or len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def _serialized_bytes(obj: dict[str, Any]) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _card_config(width_mode: str = "fill") -> dict[str, Any]:
    return {
        "update_multi": True,
        "wide_screen_mode": True,
        "width_mode": width_mode or "fill",
    }


def _find_option(options: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    target = str(key or "").strip()
    for opt in options:
        if isinstance(opt, dict) and str(opt.get("key") or "").strip() == target:
            return opt
    return None


def build_decision_card_2_0(
    card: dict[str, Any],
    *,
    intro_text: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """构造满宽、方案 3A 防截断、支持可见倒计时与取消按钮的飞书 Card JSON 2.0 决策卡。"""
    if not isinstance(card, dict):
        raise ValueError("decision_card 必须是对象")

    card_type = str(card.get("type") or card.get("action_type") or "single-choice").strip()
    if card_type == "binary":
        card_type = "single-choice"
    if card_type not in VALID_DECISION_CARD_TYPES:
        raise ValueError(
            f"不支持的 decision_card.type: {card_type!r}（支持 {' | '.join(VALID_DECISION_CARD_TYPES)}）"
        )

    caps = load_feishu_decision_card_limits()
    width_mode = str(caps["decision_card_width_mode"])
    btn_width = str(caps["decision_button_width"])
    btn_max_units = int(caps["decision_button_max_display_units"])

    cid = str(card.get("correlation_id") or card.get("proposal_id") or "").strip()
    question = str(card.get("question") or card.get("title") or "").strip()
    why = str(card.get("why") or "").strip()
    from_who = str(card.get("from") or "").strip()
    request_text = str(card.get("request") or "").strip()
    changes = card.get("changes")
    changes_str = (
        "；".join(str(c).strip() for c in changes if str(c).strip())
        if isinstance(changes, list)
        else str(changes or "").strip()
    )
    draft = str(card.get("draft") or "")
    suggestions = [str(s).strip() for s in (card.get("suggestions") or []) if str(s).strip()]
    multi = bool(card.get("multi", False))
    options = [o for o in (card.get("options") or []) if isinstance(o, dict)]
    has_irreversible = any(opt.get("reversible") is False for opt in options)

    auto_state = str(card.get("auto_select_state") or "none").strip()
    auto_at = card.get("auto_select_at")
    auto_opt_key = str(card.get("auto_select_option") or card.get("recommended") or "").strip()
    auto_meta = card.get("auto_select_meta") if isinstance(card.get("auto_select_meta"), dict) else {}
    ts_now = float(now if now is not None else time.time())

    is_countdown_armed = (
        auto_state == "armed"
        and auto_at is not None
        and not has_irreversible
        and card_type == "single-choice"
        and bool(auto_opt_key)
    )
    is_offline_cancelled = (
        auto_state == "cancelled"
        and str(auto_meta.get("reason") or "") == "offline_grace_exceeded"
    )

    title_text = (
        "请确认（含不可撤回操作）" if has_irreversible else "需要你的决策确认"
    )
    explicit_title = str(card.get("card_title") or card.get("title") or "").strip()
    if explicit_title and explicit_title != question:
        title_text = explicit_title

    def _assemble(intro_lim: int, why_lim: int, q_lim: int, changes_lim: int) -> dict[str, Any]:
        elements: list[dict[str, Any]] = []

        intro_val = _truncate_chars(str(intro_text or "").strip(), intro_lim)
        if intro_val:
            elements.append({"tag": "markdown", "content": intro_val})

        md_parts: list[str] = []
        if from_who:
            md_parts.append(f"**发起方**：{from_who}")
        if request_text:
            md_parts.append(f"**转交请求**：{_truncate_chars(request_text, why_lim)}")
        if changes_str:
            md_parts.append(f"**变更说明**：{_truncate_chars(changes_str, changes_lim)}")

        q_val = _truncate_chars(question, q_lim)
        if q_val:
            md_parts.append(f"**{q_val}**")
        why_val = _truncate_chars(why, why_lim)
        if why_val:
            md_parts.append(f"说明：{why_val}")

        if is_countdown_armed:
            due_ts = float(auto_at)
            rem_s = max(1.0, due_ts - ts_now)
            rem_phrase = format_remaining_phrase_zh(rem_s)
            due_ms = int(round(due_ts * 1000))
            rec_opt = _find_option(options, auto_opt_key)
            rec_display = format_option_core(
                auto_opt_key,
                str((rec_opt or {}).get("label") or auto_opt_key),
            )
            md_parts.append(
                f"⏱ **倒计时自动确认**：{rem_phrase}（将于 "
                f'<local_datetime millisecond="{due_ms}" format_type="time_sec"></local_datetime>'
                f" 自动选择 **{rec_display}** 并继续执行）"
            )
        elif is_offline_cancelled:
            md_parts.append(
                "ℹ 因服务曾离线超过倒计时窗口，已暂停自动选择，请手动确认。"
            )

        if options:
            opt_lines: list[str] = []
            for opt in options:
                key = str(opt.get("key") or "").strip()
                label = str(opt.get("label") or key).strip()
                effect = str(opt.get("effect") or "").strip()
                tags: list[str] = []
                if opt.get("recommended"):
                    tags.append("推荐")
                if opt.get("reversible") is False:
                    tags.append("不可撤回")
                tag_str = f"（{' · '.join(tags)}）" if tags else ""
                core = format_option_core(key, label)
                line = f"- **{core}**{tag_str}"
                if effect:
                    line += f" —— {_truncate_chars(effect, 240)}"
                opt_lines.append(line)
            md_parts.append("\n".join(opt_lines))

        if md_parts:
            elements.append({"tag": "markdown", "content": "\n\n".join(md_parts)})

        select_options = [
            {
                "text": {
                    "tag": "plain_text",
                    "content": format_dropdown_option_text(opt, max_units=80),
                },
                "value": str(opt.get("key") or "").strip(),
            }
            for opt in options
            if str(opt.get("key") or "").strip()
        ]

        if card_type == "single-choice":
            if card.get("allow_note"):
                elements.append(
                    {
                        "tag": "form",
                        "name": "decision_form",
                        "elements": [
                            {
                                "tag": "select_static",
                                "name": "selected_keys",
                                "placeholder": {"tag": "plain_text", "content": "请选择一个选项"},
                                "options": select_options,
                            },
                            {
                                "tag": "input",
                                "name": "note",
                                "placeholder": {"tag": "plain_text", "content": "补充说明（可选）"},
                            },
                            {
                                "tag": "button",
                                "name": "submit_btn",
                                "width": btn_width,
                                "text": {"tag": "plain_text", "content": "提交选择"},
                                "type": "primary",
                                "form_action_type": "submit",
                                "value": {"correlation_id": cid, "action": "submit_form"},
                            },
                        ],
                    }
                )
            else:
                for opt in options:
                    key = str(opt.get("key") or "").strip()
                    if not key:
                        continue
                    label = str(opt.get("label") or key).strip()
                    effect = str(opt.get("effect") or "").strip()
                    recommended = bool(opt.get("recommended"))
                    reversible = opt.get("reversible", True)

                    btn: dict[str, Any] = {
                        "tag": "button",
                        "width": btn_width,
                        "text": {
                            "tag": "plain_text",
                            "content": format_option_button_text(opt, max_units=btn_max_units),
                        },
                        "type": (
                            "danger"
                            if reversible is False
                            else ("primary" if recommended else "default")
                        ),
                        "value": {
                            "correlation_id": cid,
                            "key": key,
                            "action": "select_option",
                        },
                    }
                    if reversible is False:
                        btn["confirm"] = {
                            "title": {"tag": "plain_text", "content": "不可撤回操作确认"},
                            "text": {
                                "tag": "plain_text",
                                "content": _truncate_chars(
                                    effect or f"确认执行 {format_option_core(key, label)}？此操作不可撤回。",
                                    240,
                                ),
                            },
                        }
                    elements.append(btn)

            if is_countdown_armed:
                elements.append({"tag": "hr"})
                elements.append(
                    {
                        "tag": "button",
                        "width": btn_width,
                        "text": {
                            "tag": "plain_text",
                            "content": truncate_display_units(
                                "取消自动选（留待我手动决定）", btn_max_units
                            ),
                        },
                        "type": "default",
                        "value": {
                            "correlation_id": cid,
                            "action": "cancel_auto_select",
                        },
                    }
                )

        elif card_type == "multi-choice":
            if has_irreversible:
                elements.append(
                    {
                        "tag": "markdown",
                        "content": "⚠ 所列选项包含不可撤回操作，请仔细核对后再提交。",
                    }
                )
            elements.append(
                {
                    "tag": "form",
                    "name": "decision_form",
                    "elements": [
                        {
                            "tag": "multi_select_static",
                            "name": "selected_keys",
                            "placeholder": {"tag": "plain_text", "content": "请勾选一个或多个选项"},
                            "options": select_options,
                        },
                        {
                            "tag": "input",
                            "name": "note",
                            "placeholder": {"tag": "plain_text", "content": "补充说明（可选）"},
                        },
                        {
                            "tag": "button",
                            "name": "submit_btn",
                            "width": btn_width,
                            "text": {"tag": "plain_text", "content": "提交多选"},
                            "type": "primary",
                            "form_action_type": "submit",
                            "value": {"correlation_id": cid, "action": "submit_form"},
                        },
                    ],
                }
            )

        elif card_type == "text-answer":
            for sug in suggestions[:5]:
                elements.append(
                    {
                        "tag": "button",
                        "width": btn_width,
                        "text": {
                            "tag": "plain_text",
                            "content": truncate_display_units(sug, btn_max_units),
                        },
                        "type": "default",
                        "value": {
                            "correlation_id": cid,
                            "action": "quick_suggestion",
                            "suggestion_text": sug,
                        },
                    }
                )
            input_el: dict[str, Any] = {
                "tag": "input",
                "name": "answer_text",
                "placeholder": {"tag": "plain_text", "content": "请输入答复内容"},
            }
            if draft:
                input_el["default_value"] = _truncate_chars(draft, 1200)
            elements.append(
                {
                    "tag": "form",
                    "name": "decision_form",
                    "elements": [
                        input_el,
                        {
                            "tag": "button",
                            "name": "submit_btn",
                            "width": btn_width,
                            "text": {"tag": "plain_text", "content": "提交答复"},
                            "type": "primary",
                            "form_action_type": "submit",
                            "value": {"correlation_id": cid, "action": "submit_form"},
                        },
                    ],
                }
            )

        else:  # choice-and-text
            selector_tag = "multi_select_static" if multi else "select_static"
            input_el = {
                "tag": "input",
                "name": "answer_text",
                "placeholder": {"tag": "plain_text", "content": "可补充说明或直接修改草稿"},
            }
            if draft:
                input_el["default_value"] = _truncate_chars(draft, 1200)
            elements.append(
                {
                    "tag": "form",
                    "name": "decision_form",
                    "elements": [
                        {
                            "tag": selector_tag,
                            "name": "selected_keys",
                            "placeholder": {"tag": "plain_text", "content": "请选择选项"},
                            "options": select_options,
                        },
                        input_el,
                        {
                            "tag": "button",
                            "name": "submit_btn",
                            "width": btn_width,
                            "text": {"tag": "plain_text", "content": "提交决策"},
                            "type": "primary",
                            "form_action_type": "submit",
                            "value": {"correlation_id": cid, "action": "submit_form"},
                        },
                    ],
                }
            )

        return {
            "schema": "2.0",
            "config": _card_config(width_mode),
            "header": {
                "title": {"tag": "plain_text", "content": title_text},
                "template": "orange" if has_irreversible else "blue",
            },
            "body": {"elements": elements},
        }

    limits = (
        (6000, 4000, 1500, 3000),
        (2000, 1500, 800, 1200),
        (600, 600, 400, 500),
        (200, 250, 200, 200),
    )
    payload = _assemble(*limits[0])
    for lim in limits[1:]:
        if _serialized_bytes(payload) <= MAX_CARD_JSON_BYTES:
            break
        payload = _assemble(*lim)
    return payload


def _sanitize_human_copy(text: str) -> str:
    """清洗冻结卡面向人类文案：去 ``【answer】`` 协议前缀、去 ``WebUI`` 工程词、去 ``open_id``。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _ANSWER_PREFIX_RE.sub("", s)
    s = _OPEN_ID_RE.sub("", s)
    s = re.sub(r"(?i)\bWebUI\b", "工作台", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def _format_local_time(ts: float | None) -> str:
    val = float(ts if ts is not None else time.time())
    return datetime.fromtimestamp(val).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def format_selected_options_display(
    item: dict[str, Any],
    *,
    choice: str | None = None,
    choices: list[str] | None = None,
) -> str:
    """将选定选项格式化为人类可读串（遵守 ``KEY == label`` 去重）。"""
    options = [o for o in (item.get("options") or []) if isinstance(o, dict)]
    keys = [str(c).strip() for c in (choices or []) if str(c).strip()]
    if not keys and choice:
        raw = str(choice).strip()
        opt_keys = {str(o.get("key") or "").strip() for o in options}
        if "," in raw and raw not in opt_keys:
            keys = [p.strip() for p in raw.split(",") if p.strip()]
        else:
            keys = [raw]
    parts: list[str] = []
    for k in keys:
        opt = _find_option(options, k)
        if opt is not None:
            parts.append(format_option_core(k, str(opt.get("label") or k)))
        else:
            parts.append(k)
    return "、".join(parts)


def build_frozen_card_2_0(
    *,
    status: str = "answered",
    original_question: str = "",
    summary_text: str = "",
    source_surface: str | None = None,
    selected_display: str = "",
    answer_text: str = "",
    note: str = "",
    decided_at: float | None = None,
) -> dict[str, Any]:
    """统一构造四类不可点击只读冻结态 Card 2.0（抬头恒为状态结论、原问题下沉首行、满宽零工程词）。

    支持状态：
    - ``answered``：绿色 ``已提交决策``
    - ``auto_selected``：青绿 ``turquoise`` ``已按倒计时自动选择``
    - ``superseded``：灰色 ``本卡已失效``
    - ``rejected``：灰色 ``已驳回决策``
    - ``expired``：灰色 ``本卡已过期``
    """
    st = str(status or "answered").strip().lower()
    if st == "resolved":
        st = "answered"

    caps = load_feishu_decision_card_limits()
    width_mode = str(caps["decision_card_width_mode"])

    if st == "answered":
        header_title, template = "已提交决策", "green"
    elif st == "auto_selected":
        header_title, template = "已按倒计时自动选择", "turquoise"
    elif st == "rejected":
        header_title, template = "已驳回决策", "grey"
    elif st == "expired":
        header_title, template = "本卡已过期", "grey"
    else:
        st = "superseded"
        header_title, template = "本卡已失效", "grey"

    lines: list[str] = []
    clean_q = _truncate_chars(str(original_question or "").strip(), 240)
    if clean_q:
        lines.append(f"**原问题**：{clean_q}")

    clean_summary = _sanitize_human_copy(summary_text)
    clean_sel = _sanitize_human_copy(selected_display)
    clean_ans = _sanitize_human_copy(answer_text)
    clean_note = _sanitize_human_copy(note)
    surf = str(source_surface or "").strip().lower()

    if st == "answered":
        if clean_sel:
            prefix = "已在工作台选择：" if surf in {"webui", "workbench"} else "已选择："
            lines.append(f"{prefix}**{clean_sel}**")
        elif clean_ans:
            prefix = "已在工作台提交答复：" if surf in {"webui", "workbench"} else "已提交答复："
            lines.append(f"{prefix}{clean_ans}")
        elif clean_summary:
            lines.append(clean_summary)
        else:
            lines.append("已确认本次决策。")
        if clean_note:
            lines.append(f"说明：{clean_note}")
        if decided_at is not None:
            lines.append(f"提交时刻：{_format_local_time(decided_at)}")

    elif st == "auto_selected":
        if clean_sel:
            lines.append(f"已自动采纳可逆推荐项：**{clean_sel}**")
        elif clean_summary:
            lines.append(clean_summary)
        else:
            lines.append("已按倒计时自动采纳可逆推荐项。")
        lines.append(f"触发时刻：{_format_local_time(decided_at)}")
        lines.append("如与预期不符，可直接在对话中发消息调整。")

    elif st == "rejected":
        if clean_note:
            lines.append(f"已驳回本次操作，说明：{clean_note}")
        elif clean_summary:
            lines.append(clean_summary)
        else:
            lines.append("已驳回本次操作。")
        if decided_at is not None:
            lines.append(f"处理时刻：{_format_local_time(decided_at)}")

    elif st == "expired":
        lines.append(clean_summary or "该决策卡已超时失效，未执行变更。")

    else:  # superseded
        if clean_summary:
            lines.append(clean_summary)
        elif surf in {"webui", "workbench"}:
            lines.append("已在工作台继续对话，本卡自动失效")
        elif surf == "feishu":
            lines.append("已在飞书发送新消息，本卡自动失效")
        else:
            lines.append("同会话已有新决策，本卡自动失效")

    return {
        "schema": "2.0",
        "config": _card_config(width_mode),
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": template,
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": "\n\n".join(lines)},
            ]
        },
    }


def build_frozen_card_from_item(
    item: dict[str, Any],
    *,
    status: str | None = None,
    source_surface: str | None = None,
    summary_text: str = "",
) -> dict[str, Any]:
    """根据 ``DecisionInboxItem`` 字典直接生成规范冻结态 Card 2.0。"""
    res = item.get("resolution") if isinstance(item.get("resolution"), dict) else {}
    raw_status = str(status or item.get("status") or "answered").strip().lower()
    mode = str(res.get("mode") or "").strip().lower()
    if raw_status in {"resolved", "answered"} and (
        mode == "auto_select_countdown" or item.get("auto_select_state") == "triggered"
    ):
        effective_status = "auto_selected"
    elif raw_status == "resolved":
        effective_status = "answered"
    else:
        effective_status = raw_status

    actor = str(res.get("actor") or "").strip().lower()
    eff_surface = source_surface
    if not eff_surface:
        if actor in {"webui", "workbench", "human"}:
            eff_surface = "webui"
        elif actor.startswith("ou_") or actor == "feishu":
            eff_surface = "feishu"

    sel_disp = format_selected_options_display(
        item,
        choice=res.get("choice"),
        choices=res.get("choices") if isinstance(res.get("choices"), list) else None,
    )
    orig_q = str(item.get("title") or item.get("question") or "").strip()
    decided_at = res.get("decided_at") or item.get("updated_at")
    return build_frozen_card_2_0(
        status=effective_status,
        original_question=orig_q,
        summary_text=summary_text,
        source_surface=eff_surface,
        selected_display=sel_disp,
        answer_text=str(res.get("answer_text") or ""),
        note=str(res.get("note") or ""),
        decided_at=float(decided_at) if decided_at is not None else None,
    )
