"""纯卡片解析工具（从原会话输出解析遗留 ``answer-needed-by-human`` 与 UI 组件 JSON）。

供 ``workbench_queue`` 判断会话尾部是否仍挂着未回答的拍板卡片，以及供统一决策收件箱
从在线等待会话的最后一条消息提取结构化问题与选项。本模块不做任何磁盘或网络 I/O。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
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


def _coerce_str_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        val = raw.strip()
        return [val] if val else []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x or "").strip()]
    return []


def _normalize_allowed_operators(data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """统一提取并清洗卡片中的 ``allowed_operators`` 与 ``allowed_operator_labels``。"""
    raw_ops = _coerce_str_list(
        data.get("allowed_operators")
        or data.get("allowed_senders")
        or data.get("assignees")
    )
    explicit_labels = _coerce_str_list(data.get("allowed_operator_labels"))

    operators: list[str] = []
    inline_labels: list[str] = []
    seen: set[str] = set()
    has_inline_label = False

    for idx, entry in enumerate(raw_ops):
        if "|" in entry:
            op_part, lbl_part = (p.strip() for p in entry.split("|", 1))
        else:
            op_part, lbl_part = entry, ""
        if not op_part:
            continue
        norm_op = "@sender" if op_part.lower() == "@sender" else op_part
        if norm_op in seen:
            continue
        seen.add(norm_op)
        operators.append(norm_op)
        chosen_lbl = (
            explicit_labels[idx]
            if idx < len(explicit_labels) and explicit_labels[idx]
            else lbl_part
        )
        if chosen_lbl:
            has_inline_label = True
        inline_labels.append(chosen_lbl)

    if not operators:
        return [], explicit_labels

    if explicit_labels or has_inline_label:
        labels = [lbl or op for op, lbl in zip(operators, inline_labels, strict=True)]
    else:
        labels = []
    return operators, labels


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

    allowed_operators, allowed_operator_labels = _normalize_allowed_operators(data)

    auto_select_after_raw = data.get("auto_select_after")
    auto_select_after: int | None = None
    if auto_select_after_raw is not None and not isinstance(auto_select_after_raw, bool):
        try:
            auto_select_after = int(auto_select_after_raw)
        except (TypeError, ValueError):
            auto_select_after = None

    auto_select_disabled = bool(data.get("auto_select_disabled", False))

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
        "allowed_operators": allowed_operators,
        "allowed_operator_labels": allowed_operator_labels,
        "require_all": bool(data.get("require_all", False)),
        "auto_select_after": auto_select_after,
        "auto_select_disabled": auto_select_disabled,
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
            "allowed_operators": [],
            "allowed_operator_labels": [],
            "require_all": False,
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
        cleaned = f"{before}\n\n{after}".strip() if before and after else (before or after).strip()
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
        cleaned = f"{before}\n\n{after}".strip() if before and after else (before or after).strip()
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
    allowed_operator_labels = _coerce_str_list(card.get("allowed_operator_labels"))
    allowed_operators = _coerce_str_list(card.get("allowed_operators"))
    assignee_display = allowed_operator_labels or allowed_operators

    lines: list[str] = []
    if question:
        lines.append(question)
    if card.get("require_all") and assignee_display:
        lines.append(f"会签模式：需全员逐人确认（{'、'.join(assignee_display)}）")
    elif assignee_display:
        lines.append(f"指定决策人：{'、'.join(assignee_display)}")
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


_BOOKKEEPING_CARD_KINDS: frozenset[str] = frozenset(
    {"session.meta", "turn.done", "usage.tick", "error"}
)


def _strip_markdown_fences_for_card(text: str) -> str:
    if "```" not in text:
        return text
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _rec_field(rec: Any, name: str) -> Any:
    if isinstance(rec, dict):
        return rec.get(name)
    return getattr(rec, name, None)


def _is_answer_record(rec: Any) -> bool:
    if _rec_field(rec, "agent_path") or []:
        return False
    kind = _rec_field(rec, "kind")
    payload = _rec_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return False
    text: Any = None
    if kind == "user.say":
        if payload.get("command"):
            return False
        text = payload.get("text")
    elif kind == "context.inject" and payload.get("channel") == "queued_command":
        text = payload.get("body")
    return isinstance(text, str) and text.lstrip().startswith("【answer】")


_SHELL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "bash",
        "run_command",
        "terminal",
        "shell",
        "command",
        "exec_command",
        "shell_command",
        "local_shell",
    }
)
_FRAGO_ASK_SEGMENT_RE = re.compile(
    r"(?:^|[;&|]\s*|&&\s*)(?:(?:\S+/)?uv\s+run\s+(?:--\S+\s+)*)?(?:(?:\S+/)?frago)\s+(?:app\s+)?ask\b",
    re.IGNORECASE,
)
_FRAGO_ASK_HELP_RE = re.compile(r"(?:^|\s)(?:--help|-h)(?:\s|$)")
_FRAGO_ASK_READONLY_INSPECT_RE = re.compile(
    r"^\s*(?:cat|grep|rg|ag|sed|awk|head|tail|less|more|echo|printf|python\d*\s+-c)\b",
    re.IGNORECASE,
)
_ASK_TOOL_NAME_RE = re.compile(r"(?:^|[._:/-])ask(?:$|[._:/-])", re.IGNORECASE)


def _extract_command_string(args_or_cmd: Any) -> str:
    if isinstance(args_or_cmd, str):
        stripped = args_or_cmd.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return _extract_command_string(parsed)
            except json.JSONDecodeError:
                pass
        return stripped
    if isinstance(args_or_cmd, dict):
        for k in ("CommandLine", "command", "cmd", "command_line", "script", "input"):
            val = args_or_cmd.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
        nested = args_or_cmd.get("args") or args_or_cmd.get("arguments")
        if nested is not None and nested is not args_or_cmd:
            return _extract_command_string(nested)
        return ""
    if isinstance(args_or_cmd, (list, tuple)):
        return " ".join(str(x) for x in args_or_cmd if x is not None).strip()
    return str(args_or_cmd or "").strip()


def is_frago_ask_command(tool_name: str, args_or_cmd: Any) -> bool:
    """严格判定一次工具调用是否为真实 ``frago (app )?ask`` 命令调用（防 cat/grep/echo/--help 误报）。"""
    tname = str(tool_name or "").strip().lower()
    if ":" in tname:
        tname = tname.rsplit(":", 1)[-1]
    cmd = _extract_command_string(args_or_cmd)
    if tname in _SHELL_TOOL_NAMES or not tname:
        if not cmd:
            return False
        # 逐条切分 shell 命令片段（按换行或 && / ;），要求至少一条实际执行 frago [app] ask
        # 且不以 cat/grep/echo 开头、不带 --help/-h。
        segments = re.split(r"(?:\n|&&|;|\|\|)", cmd)
        for seg in segments:
            s = seg.strip()
            if not s:
                continue
            if _FRAGO_ASK_READONLY_INSPECT_RE.match(s):
                continue
            if _FRAGO_ASK_SEGMENT_RE.search(s) and not _FRAGO_ASK_HELP_RE.search(s):
                return True
        return False
    # 专用 MCP/内置 ask 工具允许通过词边界名称匹配（排除 manage_task 等含 task 子串的工具与帮助命令）
    return bool(_ASK_TOOL_NAME_RE.search(tname) and not _FRAGO_ASK_HELP_RE.search(cmd))


def _is_standalone_decision_card_json(text: str) -> bool:
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return False
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and parsed.get("frago_ui_component") == "decision-card"


def extract_tool_decision_card_if_valid(
    tool_name: str,
    args_or_cmd: Any,
    output_text: str,
    *,
    is_error: bool = False,
) -> dict[str, Any] | None:
    """五内核统一工具决策卡提取唯一纯函数：同时校验命令白名单、非错误态与合法 JSON 组件。"""
    if is_error:
        return None
    if not isinstance(output_text, str) or not output_text.strip():
        return None
    if '"frago_ui_component"' not in output_text:
        return None
    if not is_frago_ask_command(tool_name, args_or_cmd):
        # 仅当工具名为 shell 类、入参完全缺失命令字段（历史/合成记录），且 stdout 严格为独立
        # decision-card JSON 对象时允许向后兼容；凡含命令串或非 shell 工具一律受白名单拦截。
        tname = str(tool_name or "").strip().lower().rsplit(":", 1)[-1]
        has_explicit_cmd_key = isinstance(args_or_cmd, dict) and any(
            k in args_or_cmd for k in ("CommandLine", "command", "cmd", "command_line", "script", "input")
        )
        cmd_empty_and_omitted = (
            args_or_cmd is None
            or (isinstance(args_or_cmd, dict) and not args_or_cmd and not has_explicit_cmd_key)
        )
        if not (
            tname in _SHELL_TOOL_NAMES
            and cmd_empty_and_omitted
            and _is_standalone_decision_card_json(output_text)
        ):
            return None
    ui_data = _extract_ui_component_dict(output_text)
    if ui_data is None:
        return None
    return _normalize_card_detail(ui_data, fallback_question=_first_line(output_text))


def parse_human_answer_text(
    text: str,
    *,
    options: Sequence[dict[str, Any]] = (),
    action_type: str = "single-choice",
) -> dict[str, Any] | None:
    """解析 WebUI 提交的 ``【answer】...`` 文本为结构化决策字段；无法匹配合法选项时返回 None。"""
    raw = str(text or "").strip()
    if not raw.startswith("【answer】"):
        return None
    body = raw[len("【answer】") :].strip()
    if not body:
        return None

    # 优先识别 format_decision_answer(..., approved=False) 产出的「驳回：…」/「已驳回」载荷，
    # 防止 text-answer / choice-and-text 将人类驳回反转为批准通过。
    reject_parts = re.split(r"\n\s*\n", body, maxsplit=1)
    reject_head = reject_parts[0].strip()
    reject_tail = (
        reject_parts[1].strip()
        if len(reject_parts) > 1 and reject_parts[1].strip()
        else None
    )
    if (
        reject_head.startswith("驳回：")
        or reject_head.startswith("驳回:")
        or reject_head == "已驳回"
    ):
        return {
            "approved": False,
            "choice": None,
            "choices": [],
            "answer_text": None,
            "note": reject_tail or reject_head,
        }

    valid_keys = {
        str(o.get("key") or "").strip(): o
        for o in options
        if isinstance(o, dict) and str(o.get("key") or "").strip()
    }

    if action_type == "text-answer" or not valid_keys:
        return {
            "choice": None,
            "choices": [],
            "answer_text": body,
            "note": None,
        }

    # 按空行拆分为「首段选择区」与「补充说明区」
    parts = re.split(r"\n\s*\n", body, maxsplit=1)
    head_block = parts[0].strip()
    extra_note = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None

    matched_keys: list[str] = []
    # 多行列表形式：- A · label —— effect
    lines = [ln.strip() for ln in head_block.splitlines() if ln.strip()]
    if len(lines) > 1 or (lines and lines[0].startswith("- ")):
        for ln in lines:
            clean_ln = ln[2:].strip() if ln.startswith("- ") else ln
            k = clean_ln.split("·", 1)[0].strip()
            if k in valid_keys and k not in matched_keys:
                matched_keys.append(k)
    else:
        # 单行形式：A · label —— effect 或 A、B · ...
        # 优先支持「、」拼接多选
        for seg in head_block.split("、"):
            s = seg.strip()
            if not s:
                continue
            k = s.split("·", 1)[0].strip()
            if k in valid_keys and k not in matched_keys:
                matched_keys.append(k)
        if not matched_keys and head_block in valid_keys:
            # 裸单 key（如【answer】A）
            matched_keys.append(head_block)

    if not matched_keys:
        if action_type == "choice-and-text":
            return {
                "choice": None,
                "choices": [],
                "answer_text": body,
                "note": None,
            }
        # 单选/多选卡片被用户自由编辑无法命中任何合法 key → 返回 None 供调用方安全降级 superseded
        return None

    if action_type in {"single-choice", "binary"} and len(matched_keys) > 1:
        return None

    return {
        "choice": matched_keys[0] if len(matched_keys) == 1 else ",".join(matched_keys),
        "choices": matched_keys,
        "answer_text": None,
        "note": extra_note,
    }


def _record_has_live_card(rec: Any, *, prev_tool_call: Any = None) -> bool:
    if _rec_field(rec, "agent_path") or []:
        return False
    kind = _rec_field(rec, "kind")
    payload = _rec_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return False
    if kind == "agent.say":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return False
        if FENCE.search(text):
            return True
        stripped = _strip_markdown_fences_for_card(text)
        return _extract_ui_component_dict(stripped) is not None
    if kind == "tool.result":
        if (
            payload.get("is_error")
            or payload.get("isError")
            or str(payload.get("status") or "").strip().lower() == "error"
        ):
            return False
        body = (
            payload.get("body")
            or payload.get("output")
            or payload.get("content")
            or payload.get("result")
        )
        if not isinstance(body, str) or '"frago_ui_component"' not in body:
            return False
        if _extract_ui_component_dict(body) is None:
            return False
        if prev_tool_call is not None:
            call_payload = _rec_field(prev_tool_call, "payload") or {}
            if isinstance(call_payload, dict):
                tool_name = str(
                    call_payload.get("tool_name")
                    or call_payload.get("tool")
                    or call_payload.get("name")
                    or ""
                ).lower()
                raw_args = call_payload.get("args") or call_payload.get("input") or {}
                cmd = (
                    raw_args.get("command") or raw_args.get("cmd") or ""
                    if isinstance(raw_args, dict)
                    else str(raw_args)
                )
                cmd_low = str(cmd).lower()
                if tool_name in {"bash", "run_command", "terminal", "shell", "command"}:
                    if not re.search(r"\bfrago\s+(?:app\s+)?ask\b", cmd_low):
                        return False
                elif "ask" not in tool_name and "ask" not in cmd_low:
                    return False
        return True
    return False


def records_have_unanswered_interactive_card(records: Sequence[Any]) -> bool:
    """纯内存判断主会话尾轮是否挂有尚未作答的人类交互卡（供 ``session/`` 层免依赖 ``server/`` 调用）。"""
    if not records:
        return False
    has_unanswered = False
    saw_say_in_turn = False
    last_tool_calls: dict[str, Any] = {}
    last_tool_call: Any = None
    for rec in records:
        if _rec_field(rec, "agent_path") or []:
            continue
        kind = str(_rec_field(rec, "kind") or "")
        if kind in _BOOKKEEPING_CARD_KINDS:
            continue
        payload = _rec_field(rec, "payload") or {}
        if kind == "tool.call" and isinstance(payload, dict):
            cid = str(payload.get("call_id") or payload.get("id") or "")
            if cid:
                last_tool_calls[cid] = rec
            last_tool_call = rec
            continue
        if _is_answer_record(rec):
            has_unanswered = False
            saw_say_in_turn = False
            continue
        is_turn_start = kind == "user.say" or (
            kind == "context.inject"
            and isinstance(payload, dict)
            and payload.get("source") == "hook"
        )
        if is_turn_start and saw_say_in_turn:
            has_unanswered = False
            saw_say_in_turn = False
            last_tool_calls.clear()
            last_tool_call = None
        paired_call: Any = None
        if kind == "tool.result" and isinstance(payload, dict):
            cid = str(payload.get("call_id") or payload.get("id") or "")
            paired_call = last_tool_calls.get(cid) if cid else last_tool_call
        if _record_has_live_card(rec, prev_tool_call=paired_call):
            has_unanswered = True
            saw_say_in_turn = True
        elif kind == "agent.say" and isinstance(payload, dict) and str(payload.get("text") or "").strip():
            saw_say_in_turn = True
    return has_unanswered


