"""纯卡片解析工具（从原会话输出解析遗留 ``answer-needed-by-human`` 与 UI 组件 JSON）。

供 ``workbench_queue`` 判断会话尾部是否仍挂着未回答的拍板卡片，以及供统一决策收件箱
从在线等待会话的最后一条消息提取结构化问题与选项。本模块不做任何磁盘或网络 I/O。
"""

from __future__ import annotations

import json
import re
from typing import Any

import yaml

#: 卡片围栏区块的正则（见 ``frago book answer-needed-by-human``）。
FENCE = re.compile(r"```answer-needed-by-human\s*\n(.*?)```", re.DOTALL)

VALID_CARD_ACTION_TYPES: frozenset[str] = frozenset(
    {"single-choice", "multi-choice", "binary", "text-answer", "choice-and-text"}
)


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def _extract_ui_component_span(text: str) -> tuple[int, int, dict[str, Any]] | None:
    """从文本中提取 ``frago ask`` / ``frago app ask`` 输出的 ``decision-card`` JSON 及其字符跨度。"""
    if not text or '"frago_ui_component"' not in text:
        return None
    idx = text.rfind('"frago_ui_component"')
    start = text.rfind("{", 0, idx)
    if start < 0:
        return None
    decoder = json.JSONDecoder()
    try:
        obj, rel_end = decoder.raw_decode(text[start:])
    except json.JSONDecodeError:
        return None
    if isinstance(obj, dict) and obj.get("frago_ui_component") == "decision-card":
        data = obj.get("data")
        if isinstance(data, dict):
            return start, start + rel_end, data
    return None


def _extract_ui_component_dict(text: str) -> dict[str, Any] | None:
    """从文本中提取 ``frago ask`` / ``frago app ask`` 输出的 ``frago_ui_component == "decision-card"`` 数据字典。"""
    span = _extract_ui_component_span(text)
    return span[2] if span is not None else None


def _normalize_card_detail(data: dict[str, Any], *, fallback_question: str) -> dict[str, Any]:
    """统一标准化 JSON 与 YAML 围栏提取的决策卡详情。"""
    raw_options = [o for o in (data.get("options") or []) if isinstance(o, dict)]
    options: list[dict[str, Any]] = []
    recommended_key: str | None = None
    for idx, opt in enumerate(raw_options):
        key = str(opt.get("key") or opt.get("id") or chr(65 + idx)).strip()
        label = str(opt.get("label") or key).strip()
        effect = str(opt.get("effect") or opt.get("description") or "").strip()
        is_rec = bool(opt.get("recommended"))
        if is_rec and recommended_key is None:
            recommended_key = key
        options.append(
            {
                "key": key,
                "label": label,
                "effect": effect,
                "recommended": is_rec,
                "reversible": opt.get("reversible") is not False,
            }
        )
    if recommended_key is None and data.get("recommended"):
        recommended_key = str(data["recommended"]).strip() or None
        if recommended_key:
            for opt in options:
                if opt["key"] == recommended_key:
                    opt["recommended"] = True
    raw_type = str(data.get("type") or data.get("action_type") or "single-choice").strip()
    if raw_type not in VALID_CARD_ACTION_TYPES:
        raw_type = "single-choice" if options else "text-answer"
    question = str(data.get("question") or "").strip() or fallback_question
    why = str(data.get("why") or data.get("context") or "").strip()

    draft_raw = data.get("draft")
    draft = str(draft_raw).rstrip("\n") if draft_raw is not None else None

    sug_raw = data.get("suggestions")
    if isinstance(sug_raw, str):
        suggestions = [sug_raw.strip()] if sug_raw.strip() else []
    elif isinstance(sug_raw, list):
        suggestions = [str(s).strip() for s in sug_raw if str(s).strip()]
    else:
        suggestions = []

    from_val = str(data.get("from") or "").strip() or None
    request_val = str(data.get("request") or "").strip() or None

    changes_raw = data.get("changes")
    changes: str | list[str] | None
    if isinstance(changes_raw, list):
        cleaned_changes = [str(c).strip() for c in changes_raw if str(c).strip()]
        changes = cleaned_changes or None
    elif isinstance(changes_raw, str):
        changes = changes_raw.strip() or None
    else:
        changes = None

    return {
        "action_type": raw_type,
        "question": question,
        "why": why,
        "options": options,
        "recommended": recommended_key,
        "multi": bool(data.get("multi", False)),
        "draft": draft,
        "suggestions": suggestions,
        "from": from_val,
        "request": request_val,
        "changes": changes,
    }


def card_in(answer: str) -> dict[str, Any] | None:
    """判断答复里是否挂有拍板卡片；取最后一个区块，没有返回 None。"""
    ui_data = _extract_ui_component_dict(answer or "")
    if ui_data is not None:
        raw_json = json.dumps(ui_data, ensure_ascii=False, indent=2)
        options = [o for o in (ui_data.get("options") or []) if isinstance(o, dict)]
        question = str(ui_data.get("question") or "").strip() or _first_line(raw_json)
        return {
            "raw": raw_json,
            "question": question,
            "options": [str(o.get("label") or "").strip() for o in options],
            "recommended": next(
                (str(o.get("label") or "").strip() for o in options if o.get("recommended")),
                None,
            ),
        }
    found = FENCE.findall(answer or "")
    if not found:
        return None
    raw = found[-1].strip()
    card: dict[str, Any] = {
        "raw": raw,
        "question": _first_line(raw),
        "options": [],
        "recommended": None,
    }
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        return card
    if not isinstance(data, dict):
        return card
    options = [o for o in (data.get("options") or []) if isinstance(o, dict)]
    card["question"] = str(data.get("question") or "").strip() or card["question"]
    card["options"] = [str(o.get("label") or "").strip() for o in options]
    card["recommended"] = next(
        (str(o.get("label") or "").strip() for o in options if o.get("recommended")),
        None,
    )
    return card


def extract_decision_card_detail(answer: str) -> dict[str, Any] | None:
    """提取丰富结构化字段（含 option key/effect、why、action_type 等），供在线等待会话与渠道出站装配。"""
    ui_data = _extract_ui_component_dict(answer or "")
    if ui_data is not None:
        return _normalize_card_detail(ui_data, fallback_question=_first_line(answer or ""))

    found = FENCE.findall(answer or "")
    if not found:
        return None
    raw = found[-1].strip()
    question = _first_line(raw)
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        data = None
    if not isinstance(data, dict):
        return {
            "action_type": "text-answer",
            "question": question,
            "why": raw[:400],
            "options": [],
            "recommended": None,
            "multi": False,
            "draft": None,
            "suggestions": [],
            "from": None,
            "request": None,
            "changes": None,
        }
    return _normalize_card_detail(data, fallback_question=question)


def split_text_and_decision_card(text: str) -> tuple[str, dict[str, Any] | None]:
    """剥离回复中的 ``answer-needed-by-human`` 围栏或 ``decision-card`` JSON 块。

    返回 ``(前置说明正文, 结构化卡片详情 | None)``，避免把原始 YAML/JSON 围栏泄漏给渠道用户。
    """
    raw_text = text or ""
    matches = list(FENCE.finditer(raw_text))
    if matches:
        m = matches[-1]
        detail = extract_decision_card_detail(m.group(0))
        before = raw_text[: m.start()].rstrip()
        after = raw_text[m.end() :].lstrip()
        if before and after:
            cleaned = f"{before}\n\n{after}".strip()
        else:
            cleaned = (before or after).strip()
        return cleaned, detail

    span = _extract_ui_component_span(raw_text)
    if span is not None:
        start, end, data = span
        # 若 JSON 块被包在 ```json ... ``` 围栏中，一并剥除围栏壳。
        before_raw = raw_text[:start]
        after_raw = raw_text[end:]
        fence_open = re.search(r"```(?:json)?\s*\n?\Z", before_raw)
        fence_close = re.match(r"\A\s*\n?```", after_raw)
        if fence_open and fence_close:
            before_raw = before_raw[: fence_open.start()]
            after_raw = after_raw[fence_close.end() :]
        before = before_raw.rstrip()
        after = after_raw.lstrip()
        if before and after:
            cleaned = f"{before}\n\n{after}".strip()
        else:
            cleaned = (before or after).strip()
        detail = _normalize_card_detail(data, fallback_question=_first_line(raw_text))
        return cleaned, detail

    return raw_text.strip(), None


def render_decision_card_fallback_text(card: dict[str, Any]) -> str:
    """将结构化 ``decision_card`` 渲染为人类可读的纯文本降级正文（供不支持卡片的通道）。"""
    question = str(card.get("question") or card.get("title") or "").strip()
    why = str(card.get("why") or "").strip()
    from_who = str(card.get("from") or "").strip()
    request_text = str(card.get("request") or "").strip()
    changes = card.get("changes")
    draft = card.get("draft")
    suggestions = [str(s).strip() for s in (card.get("suggestions") or []) if str(s).strip()]
    options = [o for o in (card.get("options") or []) if isinstance(o, dict)]
    card_type = str(card.get("type") or card.get("action_type") or "single-choice").strip()

    lines: list[str] = []
    if question:
        lines.append(question)
    if why:
        lines.append(f"原因：{why}")
    if from_who:
        lines.append(f"发起方：{from_who}")
    if request_text:
        lines.append(f"转交请求：{request_text}")
    if changes:
        if isinstance(changes, list):
            lines.append("变更说明：" + "；".join(str(c) for c in changes if str(c).strip()))
        else:
            lines.append(f"变更说明：{changes}")
    for opt in options:
        key = str(opt.get("key") or "").strip()
        label = str(opt.get("label") or key).strip()
        effect = str(opt.get("effect") or "").strip()
        tags: list[str] = []
        if opt.get("recommended"):
            tags.append("推荐")
        if opt.get("reversible") is False:
            tags.append("不可撤回")
        tag_str = f" [{'/'.join(tags)}]" if tags else ""
        line = f"- {key} · {label}" if key else f"- {label}"
        if effect:
            line += f" —— {effect}"
        line += tag_str
        lines.append(line)
    if draft:
        lines.append(f"草稿：{draft}")
    if suggestions:
        lines.append("参考建议：" + " / ".join(suggestions))
    if card_type == "text-answer" or not options:
        lines.append("请直接回复文字即可。")
    else:
        lines.append("回复【选项KEY】或直接回复选项/说明即可。")
    return "\n".join(lines).strip()


def format_decision_answer(
    item: dict[str, Any],
    *,
    approved: bool = True,
    choice: str | None = None,
    choices: list[str] | None = None,
    answer_text: str | None = None,
    note: str | None = None,
) -> str:
    """将决策回执格式化为与 ``decisionBlock.ts`` 一致的规范 ``【answer】`` 回复串。"""
    options = {
        str(o.get("key") or "").strip(): o
        for o in (item.get("options") or [])
        if isinstance(o, dict) and str(o.get("key") or "").strip()
    }
    clean_note = str(note or "").strip()
    clean_answer = str(answer_text or "").strip()

    if not approved:
        title = str(item.get("title") or item.get("question") or "").strip()
        head = f"【answer】驳回：{title}" if title else "【answer】已驳回"
        return f"{head}\n\n{clean_note}" if clean_note else head

    keys = [str(c).strip() for c in (choices or []) if str(c).strip()]
    if not keys and choice is not None and str(choice).strip():
        raw_choice = str(choice).strip()
        if "," in raw_choice and raw_choice not in options:
            keys = [part.strip() for part in raw_choice.split(",") if part.strip()]
        else:
            keys = [raw_choice]

    parts: list[str] = []
    for k in keys:
        opt = options.get(k)
        if opt is not None:
            label = str(opt.get("label") or "").strip()
            effect = str(opt.get("effect") or "").strip()
            if label and effect:
                parts.append(f"{k} · {label} —— {effect}")
            elif label:
                parts.append(f"{k} · {label}")
            else:
                parts.append(k)
        else:
            parts.append(k)

    head = "、".join(parts)
    if head:
        base = f"【answer】{head}"
        extra_bits: list[str] = []
        if clean_answer and clean_answer != head:
            extra_bits.append(clean_answer)
        if clean_note and clean_note != head and clean_note != clean_answer:
            extra_bits.append(clean_note)
        if extra_bits:
            return f"{base}\n\n" + "\n".join(extra_bits)
        return base

    if clean_answer:
        base = f"【answer】{clean_answer}"
        if clean_note and clean_note != clean_answer:
            return f"{base}\n\n{clean_note}"
        return base

    if clean_note:
        return f"【answer】{clean_note}"

    title = str(item.get("title") or item.get("question") or "").strip()
    return f"【answer】确认批准：{title}" if title else "【answer】确认批准"

