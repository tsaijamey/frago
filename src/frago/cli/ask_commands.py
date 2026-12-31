"""会话可调用的前端交互组件生成工具（``frago app ask``）。

把原本由模型在回复末尾手写 ``answer-needed-by-human`` YAML 代码块的做法，收敛为确定性的
CLI 工具调用：

1. **按组件类型分子命令**：``single-choice``、``multi-choice``、``text-answer``、
   ``choice-and-text`` 四种交互组件各为一拍子命令。
2. **参数错当场拦下，只回当前组件的正确用例**：缺必填项、选项格式不对、选项 ``KEY`` 不是短
   标识（超长、带空白或分隔符）、跨组件混用标记、或传了不存在的参数名（如 ``--title``、
   ``--questions``），直接以非零退出码报错，并只附上当前所调那一种组件类型的 ``[Fix]``
   正确调用示例，杜绝带病输出流向前端。
3. **输出结构化 UI 组件数据**：校验通过后向 stdout 输出带 ``frago_ui_component`` 标识的
   JSON 数据包，前端工作台据此判断并直接渲染对应交互组件。
"""

from __future__ import annotations

import difflib
import json
import os
import re
from typing import Any

import click
from click import Context

from .agent_friendly import BusinessError, render_fix_lines

UI_COMPONENT_MARKER = "decision-card"

#: 选项 ``KEY`` 的形状：短标识，不是句子。
#:
#: 卡片上 KEY 只占一个 18 像素的小方块（与勾选框并排），答复也靠 ``KEY · 标题 —— 后果``
#: 这一行的 ``·`` 切回选项——两处都要求它短。上限 8 个字符容得下 ``HOLD`` / ``RETRY`` /
#: ``APPROVE`` / ``OPT-1`` 这类语义化缩写，拦得住 ``REPLY_JIRA``（10）与 ``IMPL_DYNAMIC``（12）
#: 这类被误当 KEY 用的句子。允许字符集只有字母数字与 ``-`` / ``_``：空白、``|``、``·``
#: 是三种字段分隔符，混进 KEY 会把 ``KEY|LABEL|EFFECT`` 与答复行切错位。
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,8}$")

#: 报错时统一附上的写法说明。
KEY_RULE_HINT = (
    "选项 KEY 是短标识，不是句子：只允许字母、数字、连字符（-）与下划线（_），"
    "长度 1–8 个字符，推荐直接用 A、B、C…"
)

COMPONENT_TYPES = (
    "single-choice",
    "multi-choice",
    "text-answer",
    "choice-and-text",
)

COMPONENT_SUMMARY: dict[str, str] = {
    "single-choice": "单选交互卡：用户从多个选项里选一项（可附补充说明）后点作答键发送（可标推荐项与不可撤回项）",
    "multi-choice": "多选交互卡：用户勾选一个或多个选项（可附补充说明）后点作答键发送",
    "text-answer": "文本输入卡：用户打字后点作答键发送（可附预填草稿 --draft 或可点建议 --suggestion）",
    "choice-and-text": "选加写组合卡：用户可点选选项、打字补充，或两者同时提交（可配 --multi 多选）",
}

COMPONENT_EXAMPLES: dict[str, list[str]] = {
    "single-choice": [
        (
            'frago app ask single-choice '
            '--question "SQL 模板应当绑定哪个物理表名？" '
            '--why "rtm_data 在 SIT 环境已有 98 家客户数据，立即可用" '
            '--option "A|绑定 rtm_data|直接查询 commercial_sit.public.rtm_data" '
            '--option "B|兼容双表名|默认查 rtm_data 并预留切换配置" '
            '--recommended A'
        ),
        (
            'frago app ask single-choice '
            '--question "1.4.111 要发到 PyPI 吗？" '
            '--option "A|发布|打 v1.4.111 tag 并上传 PyPI，发出去收不回" '
            '--option "B|先不发|改动留在 main，不打 tag" '
            '--recommended A --irreversible A'
        ),
    ],
    "multi-choice": [
        (
            'frago app ask multi-choice '
            '--question "本次需要同步更新哪些环境配置？" '
            '--why "本地单测已通过，可按需选择同步范围" '
            '--option "A|写入 SIT Admin DB|更新 SIT 环境技能配置表" '
            '--option "B|抽测 5 类典型客户|跑 98 家真实样本抽样验证" '
            '--recommended A'
        ),
    ],
    "text-answer": [
        (
            'frago app ask text-answer '
            '--question "请提供本次归档导出文件的命名后缀" '
            '--suggestion "2026Q3_rtm_summary" '
            '--suggestion "sit_verified_v1"'
        ),
        (
            'frago app ask text-answer '
            '--question "请确认或修改下面这段将写入变更说明的文案" '
            '--draft "本次重构对齐 SIT rtm_data 表结构，新增可选 bg 过滤参数。"'
        ),
    ],
    "choice-and-text": [
        (
            'frago app ask choice-and-text '
            '--question "本次需要执行到哪一步？（可点选并在下方补充特殊要求）" '
            '--why "推荐一步到位完成 SIT 抽样验证" '
            '--option "A|改代码 + 跑单测 + SIT 抽样验证|重构本地逻辑并写入 SIT Admin DB 抽测" '
            '--option "B|仅完成本地重构与单测|只改本地仓库与测试，不写 SIT 库" '
            '--recommended A'
        ),
    ],
}


def _overview_fixes() -> list[str]:
    """未指定或指定了错误的组件类型时，返回 4 种组件的简要入口示例。"""
    return [
        f'{t}（{COMPONENT_SUMMARY[t]}）:\n      {COMPONENT_EXAMPLES[t][0]}'
        for t in COMPONENT_TYPES
    ]


def _check_unattended_ask_guard() -> None:
    """无人值守 / 定时排程 / worker / 异步跨岗协查模式下物理阻断 `frago app ask` 出卡。

    除非调用方显式设置了 ``FRAGO_ALLOW_INTERACTIVE_ASK=1``，否则当检测到：
    - ``FRAGO_SESSION_ORIGIN == "schedule"``
    - ``FRAGO_UNATTENDED == "1"``
    - ``FRAGO_AGENT_ROLE == "worker"``
    - ``FRAGO_ASYNC_DISPATCH_CHILD == "1"``
    任意一项时立即拒绝生成 ``decision-card`` 并抛出带非阻塞指引的 ``BusinessError``。
    """
    if os.environ.get("FRAGO_ALLOW_INTERACTIVE_ASK", "").strip() == "1":
        return

    reasons: list[str] = []
    if os.environ.get("FRAGO_SESSION_ORIGIN", "").strip() == "schedule":
        reasons.append("FRAGO_SESSION_ORIGIN=schedule")
    if os.environ.get("FRAGO_UNATTENDED", "").strip() == "1":
        reasons.append("FRAGO_UNATTENDED=1")
    if os.environ.get("FRAGO_AGENT_ROLE", "").strip() == "worker":
        reasons.append("FRAGO_AGENT_ROLE=worker")
    if os.environ.get("FRAGO_ASYNC_DISPATCH_CHILD", "").strip() == "1":
        reasons.append("FRAGO_ASYNC_DISPATCH_CHILD=1")

    if not reasons:
        return

    raise BusinessError(
        f"当前处于无人值守/后台执行模式（{', '.join(reasons)}），严禁调用 `frago app ask` 生成阻塞交互卡片（decision-card）。",
        "可逆、低风险且有本机先例或明确口径的小事（如归类、打标签、状态同步、幂等日志）：直接自主收敛执行并留痕，不要停下等待点选。",
        "缺失前置条件或依据不足的事项：保持原状不猜不改，并在本轮汇报中记录缺口与已查事实。",
        "真正不可逆、高风险或超出授权边界的事项（如真删数据、外部不可撤回变更）：安全跳过执行，立即改用 `frago app propose` 将待决提案非阻塞上浮至统一决策收件箱（#sessions/inbox），并在本轮汇报中写入「待主理人确认摘要」后正常结束本轮；严禁手写 answer-needed-by-human 代码块。",
    )


class AskGroup(click.Group):
    """按组件类型分流的命令组：缺子命令或写错子命令名时直接报非零退出码并给 4 种组件入口。"""

    def resolve_command(
        self, ctx: Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        if not ctx.resilient_parsing and args and "--help" not in args and "-h" not in args:
            _check_unattended_ask_guard()
        cmd_name = args[0] if args else None
        if cmd_name:
            cmd = self.get_command(ctx, cmd_name)
            if cmd is None and not ctx.resilient_parsing:
                matches = difflib.get_close_matches(cmd_name, COMPONENT_TYPES, n=2, cutoff=0.4)
                hint = f"（你是不是想调：{', '.join(matches)}？）" if matches else ""
                raise BusinessError(
                    f"未知的交互组件类型 '{cmd_name}'{hint}。"
                    f"可用组件类型只有 4 种：{', '.join(COMPONENT_TYPES)}。",
                    *_overview_fixes(),
                )
        return super().resolve_command(ctx, args)


class AskComponentCommand(click.Command):
    """单个交互组件子命令：任何 Click 解析期异常都转成只含当前组件用例的 Friendly Feedback。"""

    def make_context(
        self,
        info_name: str | None,
        args: list[str],
        parent: Context | None = None,
        **extra: Any,
    ) -> Context:
        resilient = bool(parent.resilient_parsing) if parent is not None else False
        if not resilient and "--help" not in args and "-h" not in args:
            _check_unattended_ask_guard()
        try:
            return super().make_context(info_name, args, parent, **extra)
        except click.NoSuchOption as e:
            comp = info_name or self.name or "single-choice"
            examples = COMPONENT_EXAMPLES.get(comp, COMPONENT_EXAMPLES["single-choice"])
            raise BusinessError(
                f"{comp} 组件不存在参数 '{e.option_name}'。"
                f"请按确定性参数传参（如 --question、--option \"KEY|LABEL|EFFECT\"），不要自造字段名。",
                *examples,
            ) from e
        except (click.MissingParameter, click.BadParameter, click.UsageError) as e:
            comp = info_name or self.name or "single-choice"
            examples = COMPONENT_EXAMPLES.get(comp, COMPONENT_EXAMPLES["single-choice"])
            raise BusinessError(
                f"{comp} 组件参数错误：{e.format_message()}",
                *examples,
            ) from e


def _raise_for_component(component_type: str, message: str) -> None:
    """抛出只带当前组件类型正确用例的 BusinessError。"""
    examples = COMPONENT_EXAMPLES.get(component_type, COMPONENT_EXAMPLES["single-choice"])
    raise BusinessError(message, *examples)


def _describe_key(raw: str) -> str:
    """把一个不合规的 KEY 写进报错里：太长就报长度，不逐字回显整句。"""
    if not raw:
        return "（空）"
    if len(raw) > 24:
        return f"{raw[:24]}…（{len(raw)} 个字符）"
    return raw


def _check_key_shape(component_type: str, raw_key: str, index: int) -> None:
    """校验选项 KEY 的形状；不合规当场拒绝，不放进前端。

    这是「KEY 必须短」这条契约的唯一执行点。以前只查非空与不重复，于是 ``IMPL_DYNAMIC``
    这类整句被当成 KEY 写进卡片，前端那个 18 像素的小方块装不下，文字就溢出去压住标题、
    越过选项行边框。放在这里拦，AI 第一轮就知道该写 ``IMPL`` 或 ``A``。
    """
    if KEY_PATTERN.match(raw_key):
        return
    shown = _describe_key(raw_key)
    if not raw_key:
        reason = "KEY 不能为空"
    elif len(raw_key) > 8:
        reason = f"KEY '{shown}' 有 {len(raw_key)} 个字符，超过 8 个字符的上限"
    elif any(ch.isspace() for ch in raw_key):
        reason = f"KEY '{shown}' 含有空白字符"
    elif any(ch in raw_key for ch in "|·"):
        reason = f"KEY '{shown}' 含有分隔符（| 或 ·），这类符号会把 KEY|LABEL|EFFECT 与答复行切错位"
    else:
        reason = f"KEY '{shown}' 含有不允许的字符（只允许字母、数字、-、_）"
    _raise_for_component(
        component_type,
        f"第 {index} 个 --option 的 {reason}。{KEY_RULE_HINT}",
    )


def _parse_single_option(
    component_type: str, raw_opt: str, index: int
) -> dict[str, Any]:
    """解析单个 ``--option`` 参数，支持 ``KEY|LABEL|EFFECT`` 或 JSON 字符串。"""
    text = (raw_opt or "").strip()
    if not text:
        _raise_for_component(
            component_type,
            f"第 {index} 个 --option 为空。格式必须为 \"KEY|LABEL|EFFECT\"（例如 \"A|发布|打 tag 并上传\"）。",
        )

    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as e:
            _raise_for_component(
                component_type,
                f"第 {index} 个 --option 的 JSON 解析失败（{e.msg}）。推荐直接使用 \"KEY|LABEL|EFFECT\" 格式。",
            )
        if not isinstance(obj, dict):
            _raise_for_component(
                component_type,
                f"第 {index} 个 --option 必须是包含 key、label、effect 的对象，或使用 \"KEY|LABEL|EFFECT\" 格式。",
            )
        if "effect" not in obj and "description" in obj:
            _raise_for_component(
                component_type,
                f"第 {index} 个 --option 缺少必填字段 'effect'（检测到传了 'description'，交互卡要求写明点了会发生什么的 'effect'）。"
                f"请改用 --option \"KEY|LABEL|EFFECT\"。",
            )
        key = str(obj.get("key") or "").strip()
        label = str(obj.get("label") or "").strip()
        effect = str(obj.get("effect") or "").strip()
        if not key or not label or not effect:
            _raise_for_component(
                component_type,
                f"第 {index} 个 --option 必须同时包含非空的 key、label、effect（当前收到 key={key!r}, label={label!r}, effect={effect!r}）。",
            )
        return {
            "key": key,
            "label": label,
            "effect": effect,
            "reversible": obj.get("reversible") is not False,
            "recommended": obj.get("recommended") is True,
        }

    parts = [p.strip() for p in text.split("|", 3)]
    if len(parts) < 3 or not parts[0] or not parts[1] or not parts[2]:
        _raise_for_component(
            component_type,
            f"第 {index} 个 --option 格式错误（收到 {raw_opt!r}）。"
            f"必须用竖线分成非空的三段：\"KEY|LABEL|EFFECT\"（键|短名|点了会发生什么）。",
        )
    reversible = True
    recommended = False
    if len(parts) == 4 and parts[3]:
        for raw_flag in parts[3].split(","):
            flag = raw_flag.strip().lower()
            if not flag:
                continue
            if flag in ("recommended", "rec", "recommended=true"):
                recommended = True
            elif flag in ("irreversible", "reversible=false"):
                reversible = False
            elif flag in ("reversible", "reversible=true"):
                reversible = True
            else:
                _raise_for_component(
                    component_type,
                    f"第 {index} 个 --option 含有未知附加标记 {raw_flag.strip()!r}（仅支持 recommended / irreversible，或改用顶层参数 --recommended KEY / --irreversible KEY）。",
                )
    return {
        "key": parts[0],
        "label": parts[1],
        "effect": parts[2],
        "reversible": reversible,
        "recommended": recommended,
    }


def parse_allowed_operators(
    raw_values: tuple[str, ...] | list[str],
    *,
    on_error: Any,
) -> tuple[list[str], list[str]]:
    """解析并校验 ``--allowed-operator`` / ``--assignee`` 参数。

    支持三种输入形态：
    - 原始用户 ID（如 ``"ou_xxx"``）
    - ``"ID|显示名"``（如 ``"ou_xxx|汪婷"``）
    - ``"@sender"`` 或 ``"@sender|发起人"``（大小写不敏感，规范为 ``"@sender"``）

    返回 ``(allowed_operators, allowed_operator_labels)``；仅当至少有一项提供非空显示名时
    ``allowed_operator_labels`` 才非空（与 ``allowed_operators`` 按位置对齐，未写显示名者回落用其 ID）。
    """
    operators: list[str] = []
    raw_labels: list[str] = []
    seen_ids: set[str] = set()
    has_any_label = False

    for idx, raw_val in enumerate(raw_values, start=1):
        text = str(raw_val or "").strip()
        if not text:
            on_error(
                f'第 {idx} 个 --allowed-operator / --assignee 不能为空。'
                f'格式必须为 "ID"、"ID|显示名" 或 "@sender"（例如 "ou_xxx|汪婷"、"@sender|发起人"）。'
            )
        if "|" in text:
            parts = [p.strip() for p in text.split("|")]
            if len(parts) > 2:
                on_error(
                    f'第 {idx} 个 --allowed-operator / --assignee 格式错误（收到 {raw_val!r}）。'
                    f'格式必须为 "ID" 或 "ID|显示名"（最多包含 1 个竖线分隔符）。'
                )
            op_id, label = parts[0], parts[1]
        else:
            op_id, label = text, ""

        if not op_id:
            on_error(
                f'第 {idx} 个 --allowed-operator / --assignee 缺少用户 ID（收到 {raw_val!r}）。'
                f'格式必须为 "ID"、"ID|显示名" 或 "@sender"（例如 "ou_xxx|汪婷"）。'
            )
        if any(ch.isspace() for ch in op_id):
            on_error(
                f'第 {idx} 个 --allowed-operator / --assignee 的用户 ID {op_id!r} 不能包含空白字符。'
                f'格式必须为 "ID"、"ID|显示名" 或 "@sender"。'
            )

        norm_id = "@sender" if op_id.lower() == "@sender" else op_id
        if norm_id in seen_ids:
            on_error(
                f"指定的决策人 ID {norm_id!r} 重复出现；每个 --allowed-operator / --assignee 的 ID 必须唯一。"
            )
        seen_ids.add(norm_id)
        operators.append(norm_id)
        if label:
            has_any_label = True
        raw_labels.append(label)

    labels = (
        [lbl or op for op, lbl in zip(operators, raw_labels, strict=True)]
        if has_any_label
        else []
    )
    return operators, labels


def validate_and_build_component(
    *,
    component_type: str,
    question: str | None,
    why: str | None,
    options_raw: tuple[str, ...],
    recommended: tuple[str, ...],
    irreversible: tuple[str, ...],
    draft: str | None,
    suggestions: tuple[str, ...],
    multi: bool,
    from_teammate: bool,
    request: str | None,
    changes: str | None,
    allowed_operators: tuple[str, ...] = (),
    require_all: bool = False,
    auto_select_after: int | None = None,
    no_auto_select: bool = False,
) -> dict[str, Any]:
    """按组件类型校验所有输入参数，生成前端 UI 交互组件所需的结构化数据。"""
    _check_unattended_ask_guard()
    if component_type not in COMPONENT_TYPES:
        raise BusinessError(
            f"未知的交互组件类型 '{component_type}'。可用组件类型只有 4 种：{', '.join(COMPONENT_TYPES)}。",
            *_overview_fixes(),
        )

    q = (question or "").strip()
    if not q:
        _raise_for_component(
            component_type,
            f"{component_type} 组件缺少必填参数 --question（必须提供一句话问题，让人不看上文也能懂）。",
        )

    # ── 跨组件专属标记校验 ──────────────────────────────────────────────
    if component_type == "text-answer":
        if options_raw:
            _raise_for_component(
                component_type,
                "text-answer 组件不支持 --option（若要提供可点击的建议词，请改用 --suggestion；若要选项加输入框，请改用 choice-and-text）。",
            )
        if recommended:
            _raise_for_component(
                component_type,
                "text-answer 组件没有选项，不支持 --recommended。",
            )
        if irreversible:
            _raise_for_component(
                component_type,
                "text-answer 组件没有选项，不支持 --irreversible。",
            )
    else:
        if not options_raw:
            _raise_for_component(
                component_type,
                f"{component_type} 组件必须提供 --option（格式为 \"KEY|LABEL|EFFECT\"，至少 1 项）。",
            )

    if draft is not None and component_type not in ("text-answer", "choice-and-text"):
        _raise_for_component(
            component_type,
            f"--draft 仅支持 text-answer 与 choice-and-text 组件，{component_type} 不支持。",
        )

    if suggestions and component_type != "text-answer":
        _raise_for_component(
            component_type,
            f"--suggestion 仅支持 text-answer 组件，{component_type} 不支持（请改用 --option 定义选项）。",
        )

    if multi and component_type != "choice-and-text":
        hint = "若需要多选交互卡，请直接调用 frago ask multi-choice。" if component_type == "single-choice" else ""
        _raise_for_component(
            component_type,
            f"--multi 仅支持 choice-and-text 组件，{component_type} 不支持。{hint}".strip(),
        )

    if not from_teammate and (request is not None or changes is not None):
        _raise_for_component(
            component_type,
            "--request 与 --changes 仅在结对队友请求场景下有效，必须同时传 --from-teammate。",
        )

    # ── 解析并校验选项 ──────────────────────────────────────────────────
    # KEY 的形状在这里统一把关：JSON 写法与 KEY|LABEL|EFFECT 简写两条入口都汇到这一步，
    # 四种带选项的题型（single-choice / multi-choice / choice-and-text 及其多选）共用。
    parsed_options: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, raw_opt in enumerate(options_raw, start=1):
        opt = _parse_single_option(component_type, raw_opt, idx)
        _check_key_shape(component_type, opt["key"], idx)
        if opt["key"] in seen_keys:
            _raise_for_component(
                component_type,
                f"选项 key '{opt['key']}' 重复出现；每个 --option 的 key 必须唯一（如 A、B、C）。",
            )
        seen_keys.add(opt["key"])
        parsed_options.append(opt)

    # ── 校验推荐项与不可撤回标记 ────────────────────────────────────────
    rec_keys = [k.strip() for k in recommended if k and k.strip()]
    for k in rec_keys:
        if k not in seen_keys:
            _raise_for_component(
                component_type,
                f"--recommended 指定的 key '{k}' 不在选项列表中（当前可用 key：{', '.join(o['key'] for o in parsed_options)}）。",
            )
    for opt in parsed_options:
        if opt["key"] in rec_keys:
            opt["recommended"] = True

    total_recommended = sum(1 for o in parsed_options if o["recommended"])
    if total_recommended > 1:
        _raise_for_component(
            component_type,
            f"一张交互卡至多只能标记 1 个推荐项（--recommended），当前标记了 {total_recommended} 个。",
        )

    irr_keys = [k.strip() for k in irreversible if k and k.strip()]
    for k in irr_keys:
        if k not in seen_keys:
            _raise_for_component(
                component_type,
                f"--irreversible 指定的 key '{k}' 不在选项列表中（当前可用 key：{', '.join(o['key'] for o in parsed_options)}）。",
            )
    for opt in parsed_options:
        if opt["key"] in irr_keys:
            opt["reversible"] = False

    clean_suggestions = [s.strip() for s in suggestions if s and s.strip()]
    clean_why = why.strip() if isinstance(why, str) and why.strip() else None
    clean_draft = draft.rstrip("\n") if isinstance(draft, str) else None
    clean_request = request.strip() if from_teammate and isinstance(request, str) and request.strip() else None
    clean_changes = changes.strip() if from_teammate and isinstance(changes, str) and changes.strip() else None
    parsed_allowed_ops, parsed_allowed_labels = parse_allowed_operators(
        allowed_operators,
        on_error=lambda msg: _raise_for_component(component_type, msg),
    )
    if require_all and not parsed_allowed_ops:
        _raise_for_component(
            component_type,
            "--require-all / --countersign（全员会签模式）必须同时通过 --assignee / --allowed-operator 指定至少 1 位决策人"
            '（例如 --assignee "ou_xxx|汪婷" --assignee "ou_yyy|纪宏伟" --require-all）。',
        )

    # ── 校验可见倒计时自动选参数（严守本体 auto_select_policy 与双层安全门禁） ──
    if auto_select_after is not None and no_auto_select:
        _raise_for_component(
            component_type,
            "--auto-select-after 与 --no-auto-select 互斥，不能同时传入。",
        )
    if auto_select_after is not None:
        from frago.decision_inbox.service import (
            InvalidDecisionTransitionError,
            validate_auto_select_request,
        )

        rec_key_single = next(
            (o["key"] for o in parsed_options if o.get("recommended")), None
        )
        try:
            validate_auto_select_request(
                action_type=component_type,
                options=parsed_options,
                recommended=rec_key_single,
                auto_select_after=auto_select_after,
                from_who="teammate" if from_teammate else None,
            )
        except InvalidDecisionTransitionError as exc:
            _raise_for_component(component_type, str(exc))

    data: dict[str, Any] = {
        "type": component_type,
        "question": q,
    }
    if clean_why is not None:
        data["why"] = clean_why
    if component_type != "text-answer":
        data["options"] = parsed_options
    if component_type == "choice-and-text" and multi:
        data["multi"] = True
    if clean_draft is not None:
        data["draft"] = clean_draft
    if component_type == "text-answer" and clean_suggestions:
        data["suggestions"] = clean_suggestions
    if from_teammate:
        data["from"] = "teammate"
        if clean_request is not None:
            data["request"] = clean_request
        if clean_changes is not None:
            data["changes"] = clean_changes
    if parsed_allowed_ops:
        data["allowed_operators"] = parsed_allowed_ops
        if parsed_allowed_labels:
            data["allowed_operator_labels"] = parsed_allowed_labels
    if require_all:
        data["require_all"] = True
    if auto_select_after is not None:
        data["auto_select_after"] = int(auto_select_after)
    if no_auto_select:
        data["auto_select_disabled"] = True

    return {
        "frago_ui_component": UI_COMPONENT_MARKER,
        "component_type": component_type,
        "data": data,
        "next_action": (
            "前端交互组件数据已生成，WebUI 会将该交互卡片自动挂载到本轮最终收尾回复（Stop 消息）的正文最下方渲染；"
            "请在收尾回复中正常陈述结论并引导用户在下方卡片点选，无需再手写 answer-needed-by-human 代码块。"
        ),
    }


def _common_component_options(func: Any) -> Any:
    """为四个组件子命令挂载统一的确定性参数选项，在业务层按组件类型精准报错。"""
    decorators = [
        click.option(
            "-q",
            "--question",
            default=None,
            help="必填：一句话问题，让人不看上文也能懂。",
        ),
        click.option(
            "-w",
            "--why",
            default=None,
            help="选填：推荐理由或背景依据。",
        ),
        click.option(
            "-o",
            "--option",
            "options_raw",
            multiple=True,
            help='选项（可多次传入），格式为 "KEY|LABEL|EFFECT"，例如 "A|发布|打 tag 并上传 PyPI"。'
            "KEY 是短标识：字母数字加 - / _，1–8 个字符，推荐 A、B、C…（不是句子，"
            "写 IMPL_DYNAMIC 这类长串会被拒）。",
        ),
        click.option(
            "--recommended",
            multiple=True,
            help="选填：推荐选项的 key（至多指定 1 个，如 --recommended A）。",
        ),
        click.option(
            "--irreversible",
            multiple=True,
            help="选填：不可撤回选项的 key（可多次传入，如 --irreversible A）。",
        ),
        click.option(
            "--draft",
            default=None,
            help="选填（仅 text-answer / choice-and-text）：预填的可编辑草稿文字。",
        ),
        click.option(
            "-s",
            "--suggestion",
            "suggestions",
            multiple=True,
            help="选填（仅 text-answer）：可点击填入输入框的建议答案（可多次传入）。",
        ),
        click.option(
            "--multi",
            is_flag=True,
            default=False,
            help="选填（仅 choice-and-text）：将选项改为可多选勾选框。",
        ),
        click.option(
            "--from-teammate",
            is_flag=True,
            default=False,
            help="选填：标识这是结对队友经中继转来的请求。",
        ),
        click.option(
            "--request",
            default=None,
            help="选填（需配 --from-teammate）：队友原话。",
        ),
        click.option(
            "--changes",
            default=None,
            help="选填（需配 --from-teammate）：会改本机什么。",
        ),
        click.option(
            "--allowed-operator",
            "--assignee",
            "allowed_operators_raw",
            multiple=True,
            help='选填：指定允许操作此卡片的决策人（可多次传入），格式为 "ID"、"ID|显示名" 或 "@sender"（如 "ou_xxx|汪婷"、"@sender|发起人"）。',
        ),
        click.option(
            "--require-all",
            "--countersign",
            "require_all",
            is_flag=True,
            default=False,
            help="选填：启用全员会签模式（须配合 --assignee / --allowed-operator 使用，需全部指定决策人逐一确认后卡片才冻结并汇总回调）。",
        ),
        click.option(
            "--auto-select-after",
            type=int,
            default=None,
            help="选填（仅全可逆 single-choice 且含唯一 --recommended）：可见倒计时自动选秒数（30–3600，建议 180）；含任意不可逆项或结对请求一律拒绝。",
        ),
        click.option(
            "--no-auto-select",
            is_flag=True,
            default=False,
            help="选填：显式豁免全局默认倒计时自动选，强制留待人工拍板（与 --auto-select-after 互斥）。",
        ),
    ]
    for dec in reversed(decorators):
        func = dec(func)
    return func


def _make_subcommand(component_type: str, short_help: str) -> click.Command:
    @click.command(
        name=component_type,
        cls=AskComponentCommand,
        short_help=short_help,
        help=f"{short_help}\n\n正确调用示例:\n"
        + "\n".join(f"  {ex}" for ex in COMPONENT_EXAMPLES[component_type]),
    )
    @_common_component_options
    def _cmd(
        question: str | None,
        why: str | None,
        options_raw: tuple[str, ...],
        recommended: tuple[str, ...],
        irreversible: tuple[str, ...],
        draft: str | None,
        suggestions: tuple[str, ...],
        multi: bool,
        from_teammate: bool,
        request: str | None,
        changes: str | None,
        allowed_operators_raw: tuple[str, ...],
        require_all: bool,
        auto_select_after: int | None,
        no_auto_select: bool,
    ) -> None:
        payload = validate_and_build_component(
            component_type=component_type,
            question=question,
            why=why,
            options_raw=options_raw,
            recommended=recommended,
            irreversible=irreversible,
            draft=draft,
            suggestions=suggestions,
            multi=multi,
            from_teammate=from_teammate,
            request=request,
            changes=changes,
            allowed_operators=allowed_operators_raw,
            require_all=require_all,
            auto_select_after=auto_select_after,
            no_auto_select=no_auto_select,
        )
        # 单行紧凑输出，避免 agent 在命令后接 `| tail -N` / `| head -N` 按行截断时把多行 JSON 切碎。
        click.echo(json.dumps(payload, ensure_ascii=False))

    return _cmd


@click.group(
    name="ask",
    cls=AskGroup,
    invoke_without_command=True,
    short_help="Generate validated WebUI decision card component data",
)
@click.pass_context
def ask_group(ctx: Context) -> None:
    """生成经过严格参数校验的前端 UI 交互组件数据（替代手写 answer-needed-by-human 代码块）。

    必须指定 4 种交互组件子命令之一：single-choice、multi-choice、text-answer、choice-and-text。
    若参数缺失或格式有误，命令会直接返回非零退出码并给出对应组件类型的正确调用示例。
    """
    if ctx.invoked_subcommand is None:
        _check_unattended_ask_guard()
        click.echo(
            "Error: 请指定要生成的交互组件类型（single-choice / multi-choice / text-answer / choice-and-text）。",
            err=True,
        )
        for line in render_fix_lines(_overview_fixes()):
            click.echo(line, err=True)
        ctx.exit(1)


for _comp_type in COMPONENT_TYPES:
    ask_group.add_command(_make_subcommand(_comp_type, COMPONENT_SUMMARY[_comp_type]))
