"""入口四形态判读闸门、复合句两段接力、编排层即时回执与单轮无状态快答（Phase 1 · W1-3）。

设计约束（PM-RELEASE-20261217-FAST-RESPONSE-P1）：
1. 入口四形态判读闸门（零模型调用，本地毫秒级）：
   - ``command``（明确状态变更命令）→ 第 3 档长程严谨执行；
   - ``question``（真提问）→ 第 2 档 15–30s 有界只读快查，答完即停；
   - ``rhetorical``（反问/质疑）→ 立刻回查定位错点、认领修正并给撤回办法，不递菜单；
   - ``venting``（情绪宣泄）→ 回复压到最短，零多余动作；
   - ``ambiguous``（模糊边界句）→ 铁律按「真提问」进第 2 档只答不动，末尾交还动手权。
2. 复合句「先查 X 再做 Y」两段接力：
   - 前段 X 走第 2 档 30s 内亮出事实与原文出处；
   - 后段 Y 涉高风险/不可逆或 X 有歧义/冲突/缺证据 → 原地停下输出确认载荷，严禁盲动；
   - X 清晰无歧义且 Y 为低风险可逆明示动作 → 生成热传递证据包（``skip_full_retrieval=True``）
     交第 3 档执行链路复用，免去重复全量查证。
3. 编排层即时回执（``<= 0.2s``，零大模型调用）+ 最多 1 次单轮无状态快答（绝不做多轮 LLM 串行筛选）。
4. 本体闸 3 合规：对外执行入口挂接 ``@ontological_action(RECALL_MULTILAYER_FAST_QUERY_CONTRACT)``，
   物理锁死只读零副作用。
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from frago.def_.fast_query import (
    TIER_CD_HARD_CAP_TOKENS,
    default_initiator,
    pack_knowledge_evidence_action,
    recall_multilayer,
)
from frago.ontology.contracts import (
    ActionSignature,
    ConditionCheck,
    OntologicalActionContract,
    SideEffectSpec,
    ontological_action,
)
from frago.ontology.metamodel import Actor, OntologyEntity, Role

# 单轮快答总预算默认 25 秒（严格守住 30 秒基线，保留编排与输出余量）
DEFAULT_FAST_ASK_TIMEOUT_S: float = 25.0

# 调 lightagent 时需剥离的父进程内核覆盖环境变量（与 session/ask.py 保持一致）
_STRIPPED_KERNEL_ENV = (
    "FRAGO_KERNEL_MODEL",
    "FRAGO_KERNEL_ENDPOINT",
    "FRAGO_KERNEL_API_KEY",
    "FRAGO_KERNEL_WIRE",
    "FRAGO_COREAGENT_CWD_FILE",
)

# ── 入口四形态与复合句正则规则（纯本地确定性，零 LLM；与 frago-core prompt_gate.rs 同源对齐） ──

_SYSTEM_WRAPPER_BLOCK_RE = re.compile(
    r"<(?P<tag>frago-employee-clone|frago-employee|must-use-skill)\b[^>]*>[\s\S]*?</(?P=tag)>\s*",
    re.IGNORECASE,
)
_PROMPT_FILE_BLOCK_RE = re.compile(
    r'<frago-prompt-file\s+path="([^"]+)"[^>]*>[\s\S]*?</frago-prompt-file>',
    re.IGNORECASE,
)
_ASYNC_CALLBACK_PREFIX_RE = re.compile(r"^\s*<frago-async-callbacks?\b", re.IGNORECASE)
_ANSWER_CARD_PREFIX_RE = re.compile(r"^\s*【answer】", re.IGNORECASE)
_ANSWER_DECLINE_RE = re.compile(
    r"(?:暂不执行|不执行|仅保留|不用改|不用了|只查不改|取消|放弃|拒绝|停止在此步|"
    r"(?<![A-Za-z0-9_-])(?:cancel|abort|decline|reject|skip)(?![A-Za-z0-9_-])|do\s+not\s+execute)",
    re.IGNORECASE,
)

_VENTING_RE = re.compile(
    r"^(?:真是|太|好|真)?(?:烦死了|气死了|服了|无语了?|崩溃了?|受不了了?|搞什么鬼?|什么玩意儿?|怎么又这样|又挂了|救命|累死了|疯了)[！!。.~～\s]*$"
)
_RHETORICAL_RE = re.compile(
    r"(?:我(?:什么时候)?让你|谁让你|我不是说(?:了|过)?别|我有(?:同意|批准|授权)|你凭什么|怎么又擅自|不是说好了别|我让你(?:改|推|删|发|重启)了吗)"
)
_COMPOUND_RE = re.compile(
    r"^\s*(?:请|帮我|麻烦)?(?:先|首先)\s*"
    r"(?:查一下|查查|查|看一下|看看|看|核对一下|核对|确认一下|确认|检索|搜一下|搜|找一下|找|读一下|读)"
    r"(?P<lookup>.+?)"
    r"(?:[，,；;。]|\s)+(?:然后|再|接着|之后|顺便|并且|并)\s*(?P<action>.+?)\s*$"
)
_COMPOUND_EN_RE = re.compile(
    r"^\s*(?:please\s+)?first\s+"
    r"(?:check|look\s+up|inspect|review|search|read|verify)\s+"
    r"(?P<lookup>.+?)"
    r"(?:[,;.]\s*|\s+)(?:and\s+)?(?:then|after\s+that)\s+(?P<action>.+?)\s*$",
    re.IGNORECASE,
)
# 中文写动作词后若紧跟下列名词性后缀，则属名词定语（如「发布规则」「推送规范」「配置说明」），并非祈使写命令。
_ACTION_NOUN_SUFFIX = (
    r"(?:规则|规范|策略|政策|口径|标准|流程|文档|指南|手册|说明|记录|日志|历史|报告|"
    r"清单|状态|方案|机制|原理|条件|要求|门禁|闸门|时间|方式|渠道|制度|配置|设置|"
    r"参数|选项|文件|项|表|图|结果|问题|原因|详情|摘要|总结|版本号|版本历史|版本说明|逻辑|脚本)"
)

_EVAL_QUESTION_SUFFIX = (
    r"(?:是不是有问题|有没有问题|有没有错|有没有漏|对不对劲|对不对|正不正确|"
    r"合不合规|合不合理|靠不靠谱|正常不正常|正常吗|有没有异常|是不是错|是不是不对|"
    r"是不是正常|是不是合理|是不是合规|有没有风险|有坑吗|有问题吗|有漏吗|对吗|"
    r"妥不妥|行不行|能不能过|能不能用|准不准|全不全|有问题|报错|不对)"
)

_CHECK_VERB_PREFIX = (
    r"(?:帮我|麻烦|请)?(?:看看|看下|看一下|看一看|检查一下|检查下|检查|"
    r"核对一下|核对下|核对|确认一下|确认下|瞅一眼|过一遍|审一下|排查一下|排查下|帮我看|帮我查)"
)

_AMBIGUOUS_CHECK_RE = re.compile(
    rf"{_CHECK_VERB_PREFIX}[^。；;\n]{{1,120}}{_EVAL_QUESTION_SUFFIX}"
)
_AMBIGUOUS_STANDALONE_RE = re.compile(
    rf"{_EVAL_QUESTION_SUFFIX}[？?。!！\s]*$"
)
_AMBIGUOUS_EN_CHECK_RE = re.compile(
    r"^\s*(?:please\s+)?(?:check|review|inspect|verify)\s+(?:if|whether)\b",
    re.IGNORECASE,
)
_CONDITION_WRITE_RE = re.compile(
    r"(?:如果有问题|如果不行|如果不对|若不对|有问题的话|不合规的话|不对的话)"
    r".{0,10}(?:就|直接|顺便|帮我)?(?:改|修|推|删|重写|覆盖|发布|重启|提交|更新)"
)
_FOLLOWUP_WRITE_CLAUSE_RE = re.compile(
    r"[，,；;]\s*(?:然后|再|接着|顺便|并且|并)\s*"
    r"(?:帮我|直接|立即)?(?:改|修|推|删|重写|覆盖|发布|发版|重启|发送|群发|合并|提交|写入|保存|生成|整理成)"
)
_HIGH_RISK_ACTION_RE = re.compile(
    rf"(?:git\s+push|(?<![A-Za-z0-9_-])(?:push|publish|release|merge|restart|send|post|drop|force|delete|remove|deploy)(?![A-Za-z0-9_-])|"
    rf"(?:推送|推到远端|推到\s*origin|发布|发版|上线|删除|删掉|清空|移除|重启|发送|群发|发给|发飞书|发邮件|发推|合并|建\s*pr|创建\s*pr)(?!{_ACTION_NOUN_SUFFIX})|"
    r"rm\s+|reset\s+--hard|"
    r"(?:重启|停止|关闭|杀掉|kill).{0,8}8093|"
    r"覆盖.{0,12}(?:frago-core|prompt\.md)|"
    r"(?:修改|改动|更改|更新|重写|覆盖|删改).{0,12}(?:规则|宪法|配置|hook-rules|builtin-rules|prompt\.md|constitution|config))",
    re.IGNORECASE,
)
_LOW_RISK_WRITE_RE = re.compile(
    rf"(?:整理成|整理一份|写成|生成|起草|保存为|保存到|输出到|落盘到|记到|写入|"
    rf"(?:修改|改一下|改成|改掉|改了|改过来|直接改|按这个改|更新|创建|新建|添加|补上|补齐|重构|修复|执行|跑一下|运行|部署|安装|提交|实施|落地)(?!{_ACTION_NOUN_SUFFIX})|"
    r"(?:开始施工|可以开始施工|继续解决|继续推进|继续执行|继续做|动手吧|开干|确认执行|确认修改|确认提交|按方案执行|照做|同意|批准|放行)|"
    r"(?<![A-Za-z0-9_-])(?:commit|edit|modify|update|fix|write|create|add|refactor|implement|run|apply|save|patch|install|build|approve|proceed|continue|confirm)(?![A-Za-z0-9_-]))",
    re.IGNORECASE,
)
_QUESTION_END_RE = re.compile(
    rf"(?:[？?]|(?:吗|呢|么|嘛)[？?。!！\s]*|{_EVAL_QUESTION_SUFFIX}[？?。!！\s]*|"
    r"(?:是什么|有哪些|怎么算|怎么样|为什么|为何|在哪|哪里|多少|几个|是谁)[？?。!！\s]*)$"
)
_QUESTION_INTERROGATIVE_RE = re.compile(
    r"(?:(?:^|[，,、\s])(?:请问|想问下|问一下|问下)?(?:怎么|如何|为什么|为何|能不能|可不可以|是否需要|要不要|是不是要|该怎么|应该怎么|在哪|哪里))|"
    r"^\s*(?:what|how|why|where|when|who|which|is|are|does|do|can|could|should|would)\b",
    re.IGNORECASE,
)
_PURE_QUESTION_RE = re.compile(
    r"(?:是什么|有哪些|哪些|怎么|如何|为什么|为何|多少|几个|几点|在哪|哪里|是谁|"
    r"状态|进度|清单|列表|有没有|是否|能不能|查一下|查查|找一下|看看.*(?:现状|进度|状态|结果|列表|待办|排程)|"
    r"^\s*(?:what|how|why|where|when|who|which|is|are|does|do|can|could|should|would)\b|"
    r"[？?]\s*$)",
    re.IGNORECASE,
)
_READONLY_REPORT_CLAUSE_RE = re.compile(
    r"^(?:告诉我|说一下|给我看|列出|说明|解释|回答|tell\s+me|explain|show\s+me|list)\b",
    re.IGNORECASE,
)

_FAST_ASK_PROMPT = """\
你是 Frago 30 秒只读知识快查助手（无工具、物理只读、单轮直答）。
请严格仅依据下方「确定性证据包」回答问题，遵守以下铁律：
1. 只基于给定证据回答，关键事实、数字、规则必须标注原文出处链接（保留 `[名称](file:///...)`）。
2. 绝对禁止编造证据包中不存在的事实、路径、价格或结论。
3. 若证据包中两篇文档对同一事项存在明显时间/版本/结论冲突，必须在开头显式写出 `【口径冲突】`，列出两方出处与差异，并建议升级至长程严谨查证。
4. 若证据包不足以回答问题，必须在开头显式写出 `【证据不足】`，说明已查范围与缺口，并建议升级至长程严谨查证。
5. 精炼直接，不要寒暄，不要建议修改任何文件。

用户问题：{query}
已检索范围：{searched_scope}
预算与截断说明：{truncated_notice}

=== 确定性证据包开始 ===
{bundle_text}
=== 确定性证据包结束 ===

请直接给出带出处的准确答复："""


@dataclass(frozen=True)
class PromptGateDecision:
    """入口四形态判读闸门的确定性输出。"""

    raw_input: str
    detected_form: str
    """``command`` | ``question`` | ``rhetorical`` | ``venting`` | ``ambiguous`` | ``exempt``."""
    effective_form: str
    """模糊句按铁律折算为 ``question``。"""
    route_tier: str
    """``tier0_minimal`` | ``tier0_correct`` | ``tier2_fast_readonly`` | ``tier3_rigorous_exec`` | ``exempt``."""
    allow_write: bool
    is_compound: bool = False
    lookup_segment: str = ""
    action_segment: str = ""
    action_risk: str = "none"
    """``none`` | ``low_risk_reversible`` | ``high_risk``."""
    requires_confirmation: bool = False
    handoff_prompt: str = ""
    reason: str = ""
    is_exempt: bool = False
    exempt_reason: str = ""
    readonly_lock: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def unwrap_prompt_envelope(text: str) -> tuple[str, bool, str]:
    """剥离系统外壳标签并识别系统内部异步回调豁免（与 Rust prompt_gate.rs 同源对齐）。

    Returns:
        ``(cleaned_user_text, is_exempt, exempt_reason)``
    """
    raw = (text or "").strip()
    if not raw:
        return "", False, ""

    if _ASYNC_CALLBACK_PREFIX_RE.match(raw):
        return raw, True, "async_callback"

    # 剥离 <frago-employee ...> / <frago-employee-clone ...> / <must-use-skill ...> 外壳
    stripped = _SYSTEM_WRAPPER_BLOCK_RE.sub("", raw).strip()
    if _ASYNC_CALLBACK_PREFIX_RE.match(stripped):
        return stripped, True, "async_callback"

    # 还原 <frago-prompt-file path="..."> 指向的原文（单文件读取上限 256 KB）
    if "<frago-prompt-file" in stripped.lower():
        loaded_callback = False

        def _replace_pf(match: re.Match[str]) -> str:
            nonlocal loaded_callback
            file_path = match.group(1).strip()
            if file_path:
                try:
                    p = Path(file_path)
                    if p.is_file():
                        with p.open("rb") as fh:
                            content = fh.read(256 * 1024).decode("utf-8", errors="replace").strip()
                        if content:
                            if _ASYNC_CALLBACK_PREFIX_RE.match(content):
                                loaded_callback = True
                            return content
                except OSError:
                    pass
            return ""

        restored = _PROMPT_FILE_BLOCK_RE.sub(_replace_pf, stripped).strip()
        restored = _SYSTEM_WRAPPER_BLOCK_RE.sub("", restored).strip()
        if loaded_callback or _ASYNC_CALLBACK_PREFIX_RE.match(restored):
            return restored, True, "async_callback"
        stripped = restored

    return stripped, False, ""


@dataclass(frozen=True)
class AckReceipt:
    """编排层即时回执（<= 0.2s，零大模型调用）。"""

    timestamp_ms: int
    ack_latency_ms: int
    route_tier: str
    detected_form: str
    effective_form: str
    is_compound: bool
    readonly_enforced: bool
    llm_called: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_action_risk(action_text: str) -> str:
    """对复合句后段 Y 或写动作进行确定性风险定级。"""
    text = (action_text or "").strip()
    if not text:
        return "none"
    if _HIGH_RISK_ACTION_RE.search(text):
        return "high_risk"
    if _LOW_RISK_WRITE_RE.search(text):
        return "low_risk_reversible"
    # 含状态变更意图但无法确认低风险可逆时，保守归高风险需确认
    return "high_risk"


def classify_prompt_form(text: str) -> PromptGateDecision:
    """入口四形态判读闸门（纯本地确定性，零 LLM，毫秒级；与 Rust prompt_gate.rs 同源对齐）。"""
    raw, is_exempt, exempt_reason = unwrap_prompt_envelope(text)
    if is_exempt:
        return PromptGateDecision(
            raw_input=raw,
            detected_form="exempt",
            effective_form="exempt",
            route_tier="exempt",
            allow_write=True,
            is_exempt=True,
            exempt_reason=exempt_reason,
            readonly_lock=False,
            reason=f"系统内部调度回调唤醒（{exempt_reason}），豁免只读硬锁",
        )

    if not raw:
        return PromptGateDecision(
            raw_input=raw,
            detected_form="ambiguous",
            effective_form="question",
            route_tier="tier2_fast_readonly",
            allow_write=False,
            readonly_lock=True,
            handoff_prompt="需要我帮你查哪一项具体信息吗？",
            reason="空输入按只读提问兜底",
        )

    # 0. 交互卡片确认拍板回复（【answer】...）
    if _ANSWER_CARD_PREFIX_RE.match(raw):
        if _ANSWER_DECLINE_RE.search(raw):
            return PromptGateDecision(
                raw_input=raw,
                detected_form="question",
                effective_form="question",
                route_tier="tier2_fast_readonly",
                allow_write=False,
                readonly_lock=True,
                reason="用户在确认卡片中选择了暂不执行/取消，保持本轮物理只读",
            )
        return PromptGateDecision(
            raw_input=raw,
            detected_form="command",
            effective_form="command",
            route_tier="tier3_rigorous_exec",
            allow_write=True,
            action_risk="low_risk_reversible",
            requires_confirmation=False,
            readonly_lock=False,
            reason="用户在交互确认卡片中给出明确拍板回复，放行执行",
        )

    # 1. 情绪宣泄
    if _VENTING_RE.match(raw):
        return PromptGateDecision(
            raw_input=raw,
            detected_form="venting",
            effective_form="venting",
            route_tier="tier0_minimal",
            allow_write=False,
            readonly_lock=True,
            reason="无具体业务指向的情绪宣泄，回复压至最短且零动作",
        )

    # 2. 反问 / 质疑（指向系统刚做错的事或越权动作）
    if _RHETORICAL_RE.search(raw):
        return PromptGateDecision(
            raw_input=raw,
            detected_form="rhetorical",
            effective_form="rhetorical",
            route_tier="tier0_correct",
            allow_write=False,
            readonly_lock=True,
            reason="指向已发生越权或错误的反问质疑，需立即定位错点并撤回修正，不递菜单",
        )

    # 3. 复合句「先查 X 再做 Y」识别（中英文）
    m_comp = _COMPOUND_RE.match(raw) or _COMPOUND_EN_RE.match(raw)
    if m_comp:
        lookup_seg = m_comp.group("lookup").strip(" ：:，,。")
        action_seg = m_comp.group("action").strip(" ：:，,。")
        # 仅当后段 Y 确实包含写/变动作且非纯提问/转述时才走两段接力
        action_is_readonly_report = bool(
            _READONLY_REPORT_CLAUSE_RE.match(action_seg)
            or _QUESTION_END_RE.search(action_seg)
            or _QUESTION_INTERROGATIVE_RE.search(action_seg)
        )
        if not action_is_readonly_report and (
            _HIGH_RISK_ACTION_RE.search(action_seg) or _LOW_RISK_WRITE_RE.search(action_seg)
        ):
            risk = classify_action_risk(action_seg)
            return PromptGateDecision(
                raw_input=raw,
                detected_form="command",
                effective_form="compound_lookup_then_action",
                route_tier="tier2_fast_readonly",
                allow_write=False,  # 第一段 X 物理只读；Y 须经两段接力闸门放行
                is_compound=True,
                lookup_segment=lookup_seg,
                action_segment=action_seg,
                action_risk=risk,
                requires_confirmation=(risk == "high_risk"),
                readonly_lock=(risk == "high_risk"),
                reason=(
                    f"识别到复合句（先查 X 再做 Y），前段 X 先走第 2 档只读快查亮事实，"
                    f"后段 Y 风险评级={risk}"
                ),
            )

    # 4. 模糊边界句（例如「帮我看看 frago-dev 的发布规则 FDEV-ANCHOR-RELEASE-GATE 是不是有问题」「上次报告里的报价对不对」）
    # 必须在明确命令之前判出，严禁被宾语中的业务名词（「发布规则」「配置」「RELEASE」）反转为写命令。
    is_condition_or_followup_write = bool(
        _CONDITION_WRITE_RE.search(raw) or _FOLLOWUP_WRITE_CLAUSE_RE.search(raw)
    )
    if (
        (
            _AMBIGUOUS_CHECK_RE.search(raw)
            or _AMBIGUOUS_STANDALONE_RE.search(raw)
            or _AMBIGUOUS_EN_CHECK_RE.search(raw)
        )
        and not is_condition_or_followup_write
    ):
        return PromptGateDecision(
            raw_input=raw,
            detected_form="ambiguous",
            effective_form="question",
            route_tier="tier2_fast_readonly",
            allow_write=False,
            readonly_lock=True,
            handoff_prompt="需要我按这个结果去调整吗？",
            reason="模糊边界问询，按铁律归真提问走第 2 档只读快查，只答不动并将动手权交还用户",
        )

    # 5. 明确状态变更命令（非疑问句尾、非疑问句式、含明确祈使写/变/发/删/推/重启/确认执行等动作）
    has_write_intent = bool(
        is_condition_or_followup_write
        or _HIGH_RISK_ACTION_RE.search(raw)
        or _LOW_RISK_WRITE_RE.search(raw)
    )
    ends_with_question = bool(_QUESTION_END_RE.search(raw))
    is_interrogative_question = bool(_QUESTION_INTERROGATIVE_RE.search(raw))
    if has_write_intent and not ends_with_question and not is_interrogative_question:
        risk = classify_action_risk(raw)
        return PromptGateDecision(
            raw_input=raw,
            detected_form="command",
            effective_form="command",
            route_tier="tier3_rigorous_exec",
            allow_write=True,
            action_risk=risk,
            requires_confirmation=(risk == "high_risk"),
            readonly_lock=False,
            reason="明确包含状态变更动作与目标对象，路由至第 3 档长程严谨执行",
        )

    # 6. 真提问（或拿不准的输入：铁律判不清一律按真提问走只读快查）
    if _PURE_QUESTION_RE.search(raw) or ends_with_question:
        return PromptGateDecision(
            raw_input=raw,
            detected_form="question",
            effective_form="question",
            route_tier="tier2_fast_readonly",
            allow_write=False,
            readonly_lock=True,
            reason="真提问，进入第 2 档有界只读快查，答完即停零副作用",
        )

    return PromptGateDecision(
        raw_input=raw,
        detected_form="ambiguous",
        effective_form="question",
        route_tier="tier2_fast_readonly",
        allow_write=False,
        readonly_lock=True,
        handoff_prompt="需要我按这个结果去调整吗？",
        reason="意图边界不明确，按铁律归真提问走第 2 档只读快查，零越权改动",
    )


def build_orchestrator_ack(
    decision: PromptGateDecision,
    *,
    started_monotonic: float,
    domains: Sequence[str] | None = None,
) -> AckReceipt:
    """编排层即时回执生成器（<= 0.2s，绝对不调用大模型）。"""
    elapsed_ms = int((time.monotonic() - started_monotonic) * 1000)
    scope_desc = f"指定域({', '.join(domains)})" if domains else "全量知识域 + 产物与规范层"
    if decision.is_compound:
        msg = (
            f"【即时回执 · 只读前段】已识别复合请求，先在 {scope_desc} 只读快查前段「{decision.lookup_segment}」"
            f"（零写盘，≤30s 亮出处），随后按证据清晰度与风险决定后段衔接。"
        )
    elif decision.detected_form == "ambiguous":
        msg = (
            f"【即时回执 · 只读快查】正在 {scope_desc} 核对事实与出处（物理只读、不改动任何文件），"
            "查清后交由你决定是否调整。"
        )
    else:
        msg = f"【即时回执 · 只读快查】正在 {scope_desc} 确定性定位装包并单轮核对出处（物理只读、≤30s）。"

    return AckReceipt(
        timestamp_ms=int(time.time() * 1000),
        ack_latency_ms=elapsed_ms,
        route_tier=decision.route_tier,
        detected_form=decision.detected_form,
        effective_form=decision.effective_form,
        is_compound=decision.is_compound,
        readonly_enforced=True,
        llm_called=False,
        message=msg,
    )


# ── 本体闸 3：三层合一快查与单轮快答动作契约 ───────────────────────────────

RECALL_MULTILAYER_FAST_QUERY_CONTRACT = OntologicalActionContract(
    norm_id="recall_multilayer_fast_query",
    signature=ActionSignature(
        parameters=(
            "initiator",
            "prompt",
            "domains",
            "include_sessions",
            "max_tokens",
            "timeout_s",
            "use_llm",
            "cache_reuse",
            "data_slots",
            "books_dir",
            "data_root",
            "book_dir",
            "on_ack",
            "llm_caller",
        ),
        initiator_types=(Actor, Role),
        input_types={
            "prompt": str,
            "include_sessions": bool,
            "max_tokens": int,
            "use_llm": bool,
            "cache_reuse": bool,
        },
        return_type=dict,
    ),
    preconditions=(
        ConditionCheck(
            description="prompt MUST be a non-empty string.",
            predicate=lambda args: bool(str(args.get("prompt") or "").strip()),
        ),
        ConditionCheck(
            description="max_tokens MUST be between 1 and 50,000.",
            predicate=lambda args: 1 <= int(args.get("max_tokens", 0)) <= 50_000,
        ),
        ConditionCheck(
            description="timeout_s MUST be positive and <= 60 seconds.",
            predicate=lambda args: 0 < float(args.get("timeout_s", 0)) <= 60.0,
        ),
    ),
    postconditions=(
        ConditionCheck(
            description="Result MUST include gate decision, zero write side effects, and <= 1 LLM call.",
            predicate=lambda ctx: (
                isinstance(ctx["result"].get("gate"), dict)
                and ctx["result"].get("readonly_enforced") is True
                and int(ctx["result"].get("llm_calls", 0)) <= 1
            ),
        ),
    ),
    invariants=(
        ConditionCheck(
            description="Fast response channel is physically read-only and NEVER mutates files, ledgers, or configs.",
            predicate=lambda _ctx: True,
        ),
    ),
    side_effects=SideEffectSpec(mutates_targets=(), emits_events=(), produces_artifacts=()),
)


def _default_lightagent_call(prompt: str, timeout_s: float) -> tuple[str, str]:
    """参照 ``session/ask.py`` 范式，通过 ``frago-core --mode chat --as-role lightagent`` 单轮无状态快答。"""
    from frago.agent_driver import kernel_backend

    clean_env = dict(os.environ)
    saved: dict[str, str] = {}
    for key in _STRIPPED_KERNEL_ENV:
        clean_env.pop(key, None)
        if key in os.environ:
            saved[key] = os.environ.pop(key)
    try:
        turn = kernel_backend.run_chat_turn(
            prompt,
            cwd=os.getcwd(),
            role="lightagent",
            timeout_s=max(1.0, timeout_s),
            env=clean_env,
        )
        return str(turn.status), (turn.text or "").strip()
    except Exception as exc:  # noqa: BLE001
        return "error", str(exc)
    finally:
        os.environ.update(saved)


def _detect_local_conflict_signals(citations: Sequence[dict[str, Any]], bundle_text: str) -> list[str]:
    """轻量启发式检测同域多文档潜在冲突标记（如显式「已废弃/冲突/相反/旧版 vs 新版」并存）。"""
    if len(citations) < 2 or not bundle_text:
        return []
    signals: list[str] = []
    # 检查同一知识域是否同时命中多篇互相标注冲突/不同版本的文档
    by_domain: dict[str, list[dict[str, Any]]] = {}
    for c in citations:
        if c.get("layer") == "def":
            by_domain.setdefault(str(c.get("domain")), []).append(c)
    for dom, items in by_domain.items():
        if len(items) < 2:
            continue
        names = " ".join(str(i.get("name", "")).lower() for i in items)
        has_conflict_words = (
            ("冲突" in bundle_text or "矛盾" in bundle_text or "conflict" in names)
            or (("旧版" in bundle_text and "新版" in bundle_text) and ("废弃" in bundle_text or "覆盖" in bundle_text))
        )
        if has_conflict_words:
            signals.append(f"知识域 `{dom}` 命中多篇可能存在版本/口径冲突的文档（{', '.join(i['name'] for i in items[:4])}）")
    return signals


def _build_confirmation_card(
    decision: PromptGateDecision,
    *,
    citations: Sequence[dict[str, Any]],
    conflict_notes: Sequence[str],
) -> dict[str, Any]:
    """生成可供 ``frago app ask single-choice`` 消费的复合句后段确认载荷。"""
    why_parts = [f"后段动作「{decision.action_segment}」风险评级为 {decision.action_risk}"]
    if conflict_notes:
        why_parts.append("；".join(conflict_notes))
    return {
        "type": "single-choice",
        "question": f"前段查证已完成，是否继续执行后段动作：「{decision.action_segment}」？",
        "recommended": "B",
        "why": "；".join(why_parts),
        "options": [
            f"A|按前段证据执行|{decision.action_segment}",
            "B|仅保留查证结果，暂不执行|停止在此步，不改动任何文件或状态",
        ],
        "evidence_citations": [c["file_uri"] for c in citations[:8] if c.get("file_uri")],
    }


def _build_hot_handoff_payload(
    decision: PromptGateDecision,
    *,
    evidence_pack: dict[str, Any],
    answer_text: str,
) -> dict[str, Any]:
    """生成低风险可逆复合句的热传递证据包，交第 3 档执行员免重复全量检索。"""
    return {
        "pre_verified": True,
        "skip_full_retrieval": True,
        "lookup_segment": decision.lookup_segment,
        "action_segment": decision.action_segment,
        "action_risk": decision.action_risk,
        "verified_summary": answer_text,
        "packed_tokens": evidence_pack.get("packed_tokens", 0),
        "citations": evidence_pack.get("citations", []),
        "bundle_text": evidence_pack.get("bundle_text", ""),
    }


@ontological_action(RECALL_MULTILAYER_FAST_QUERY_CONTRACT)
def recall_multilayer_fast_query_action(
    initiator: OntologyEntity,
    *,
    prompt: str,
    domains: Sequence[str] | None = None,
    include_sessions: bool = False,
    max_tokens: int = TIER_CD_HARD_CAP_TOKENS,
    timeout_s: float = DEFAULT_FAST_ASK_TIMEOUT_S,
    use_llm: bool = True,
    cache_reuse: bool = False,
    data_slots: Sequence[str | Path] | None = None,
    books_dir: Path | None = None,
    data_root: Path | None = None,
    book_dir: Path | None = None,
    on_ack: Callable[[AckReceipt], None] | None = None,
    llm_caller: Callable[[str, float], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """端到端 Phase 1 快速响应统一入口（挂接本体闸 3，物理只读零副作用）。"""
    started = time.monotonic()
    decision = classify_prompt_form(prompt)

    # 非第 2 档（纯情绪宣泄 / 反问质疑 / 非复合明确纯命令）：直接返回精确路由决策，不误走只读快查
    if decision.route_tier != "tier2_fast_readonly":
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "gate": decision.to_dict(),
            "ack": None,
            "readonly_enforced": True,
            "llm_calls": 0,
            "answer_source": "gate_routed",
            "answer": "",
            "evidence_clear": True,
            "upgrade_suggested": decision.route_tier == "tier3_rigorous_exec",
            "relay_decision": "none",
            "duration_ms": duration_ms,
        }

    # Step 1: 编排层 <= 0.2s 即时回执（绝对零模型调用）
    ack = build_orchestrator_ack(decision, started_monotonic=started, domains=domains)
    if on_ack is not None:
        on_ack(ack)

    # Step 2: 确定性检索与体量感知装包
    lookup_query = decision.lookup_segment if decision.is_compound else prompt.strip()
    if domains or data_slots:
        evidence = pack_knowledge_evidence_action(
            initiator,
            domains=list(domains) if domains else None,
            query=lookup_query,
            max_tokens=max_tokens,
            cache_reuse=cache_reuse,
            data_slots=list(data_slots) if data_slots else None,
            books_dir=books_dir,
        )
        searched_scope = (
            f"知识域={evidence['domains'] or '自动路由'}"
            + (f"，数据槽位={len(data_slots or ())} 个" if data_slots else "")
        )
    else:
        evidence = recall_multilayer(
            lookup_query,
            domains=None,
            include_sessions=include_sessions,
            max_tokens=max_tokens,
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            initiator=initiator,
        )
        def_domains = evidence["layers"]["def"]["searched_domains"]
        searched_scope = (
            f"结论层({len(def_domains)} 域) + 产物层(data:) + 规范层(book)"
            + (" + 过程层(session --no-expand)" if include_sessions else "")
        )

    citations = evidence.get("citations") or []
    bundle_text = str(evidence.get("bundle_text") or "").strip()
    truncated_notice = str(evidence.get("truncated_notice") or "无截断")
    packed_tokens = int(evidence.get("packed_tokens") or 0)

    # Step 3: 查无实据早停——绝不瞎编，明示已查范围并给出升级长程查证入口
    if not bundle_text or not citations:
        no_ev_msg = (
            f"【查无实据】在当前就绪范围（{searched_scope}）内未命中与「{lookup_query}」直接匹配的文档证据。\n"
            f"- 已查范围：{searched_scope}\n"
            f"- 升级建议：如需跨历史原始会话或联网深度调研，请转入第 3 档长程严谨查证链路（或追加 `--include-sessions` / `frago session search`）。"
        )
        relay = "stop_for_confirmation" if decision.is_compound else "none"
        confirm_card = (
            _build_confirmation_card(decision, citations=[], conflict_notes=["前段查无实据"])
            if decision.is_compound
            else None
        )
        return {
            "gate": decision.to_dict(),
            "ack": ack.to_dict(),
            "readonly_enforced": True,
            "llm_calls": 0,
            "answer_source": "no_evidence",
            "answer": no_ev_msg,
            "evidence_clear": False,
            "upgrade_suggested": True,
            "searched_scope": searched_scope,
            "packed_tokens": packed_tokens,
            "truncated_notice": truncated_notice,
            "citations": [],
            "relay_decision": relay,
            "confirmation_card": confirm_card,
            "hot_handoff_payload": None,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    # Step 4: 单轮无状态快答（最多 1 次 LLM 调用，绝不做多轮 LLM 串行筛选）
    local_conflicts = _detect_local_conflict_signals(citations, bundle_text)
    llm_calls = 0
    answer_source = "deterministic_pack"
    answer_text = ""
    fallback_note = ""

    if use_llm:
        elapsed = time.monotonic() - started
        remaining = float(timeout_s) - elapsed
        if remaining <= 1.0:
            answer_source = "timeout_fallback"
            fallback_note = f"逼近超时阈值（已耗时 {elapsed:.1f}s / 上限 {timeout_s:.1f}s），按超时保护止损回传已定位候选出处。"
        else:
            ask_prompt = _FAST_ASK_PROMPT.format(
                query=lookup_query,
                searched_scope=searched_scope,
                truncated_notice=truncated_notice,
                bundle_text=bundle_text,
            )
            caller = llm_caller or _default_lightagent_call
            llm_calls = 1
            status, text = caller(ask_prompt, remaining)
            if status == "ok" and text:
                answer_source = "lightagent"
                answer_text = text
            else:
                answer_source = "fallback"
                fallback_note = f"单轮快答模型返回 {status}（{text or '无详情'}），已回退确定性证据出处清单。"

    if not answer_text:
        cite_lines = [
            f"- [{c['domain']}/{c['name']}]({c['file_uri']}) (score={c.get('score', '-')}, ~{c.get('estimated_tokens', 0)} tok)"
            for c in citations[:12]
        ]
        header = f"【确定性快查结果】{fallback_note}\n" if fallback_note else "【确定性快查结果】\n"
        conflict_block = (
            "\n【口径冲突提示】\n" + "\n".join(f"- {s}" for s in local_conflicts) + "\n"
            if local_conflicts
            else ""
        )
        answer_text = (
            f"{header}{conflict_block}"
            f"已命中 {len(citations)} 处出处（装包体量 {packed_tokens:,} Tok/1.5；{truncated_notice}）：\n"
            + "\n".join(cite_lines)
        )

    # 模糊句铁律：末尾将动手权交还用户
    if decision.handoff_prompt and decision.handoff_prompt not in answer_text:
        answer_text = f"{answer_text.rstrip()}\n\n{decision.handoff_prompt}"

    # 判断证据是否清晰无冲突
    has_conflict_or_gap = (
        bool(local_conflicts)
        or "【口径冲突】" in answer_text
        or "【证据不足】" in answer_text
        or answer_source == "timeout_fallback"
    )
    evidence_clear = not has_conflict_or_gap
    upgrade_suggested = has_conflict_or_gap

    # Step 5: 复合句后段 Y 两段接力决策
    relay_decision = "none"
    confirmation_card: dict[str, Any] | None = None
    hot_handoff_payload: dict[str, Any] | None = None

    if decision.is_compound:
        if decision.action_risk == "high_risk" or not evidence_clear:
            relay_decision = "stop_for_confirmation"
            confirmation_card = _build_confirmation_card(
                decision,
                citations=citations,
                conflict_notes=local_conflicts
                or (["前段查证存在未决冲突或证据不足"] if not evidence_clear else []),
            )
        else:
            relay_decision = "hot_handoff_ready"
            hot_handoff_payload = _build_hot_handoff_payload(
                decision,
                evidence_pack=evidence,
                answer_text=answer_text,
            )

    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "gate": decision.to_dict(),
        "ack": ack.to_dict(),
        "readonly_enforced": True,
        "llm_calls": llm_calls,
        "answer_source": answer_source,
        "answer": answer_text,
        "evidence_clear": evidence_clear,
        "upgrade_suggested": upgrade_suggested,
        "conflict_notes": local_conflicts,
        "searched_scope": searched_scope,
        "packed_tokens": packed_tokens,
        "truncated_notice": truncated_notice,
        "citations": citations,
        "relay_decision": relay_decision,
        "confirmation_card": confirmation_card,
        "hot_handoff_payload": hot_handoff_payload,
        "duration_ms": duration_ms,
    }


def run_fast_response(
    prompt: str,
    *,
    domains: Sequence[str] | None = None,
    include_sessions: bool = False,
    max_tokens: int = TIER_CD_HARD_CAP_TOKENS,
    timeout_s: float = DEFAULT_FAST_ASK_TIMEOUT_S,
    use_llm: bool = True,
    cache_reuse: bool = False,
    data_slots: Sequence[str | Path] | None = None,
    books_dir: Path | None = None,
    data_root: Path | None = None,
    book_dir: Path | None = None,
    on_ack: Callable[[AckReceipt], None] | None = None,
    llm_caller: Callable[[str, float], tuple[str, str]] | None = None,
    initiator: OntologyEntity | None = None,
) -> dict[str, Any]:
    """Phase 1 快速响应便捷入口（自动构造发起者并穿透本体闸 3 守卫）。"""
    return recall_multilayer_fast_query_action(
        initiator or default_initiator(),
        prompt=prompt,
        domains=list(domains) if domains is not None else None,
        include_sessions=include_sessions,
        max_tokens=max_tokens,
        timeout_s=timeout_s,
        use_llm=use_llm,
        cache_reuse=cache_reuse,
        data_slots=list(data_slots) if data_slots is not None else None,
        books_dir=books_dir,
        data_root=data_root,
        book_dir=book_dir,
        on_ack=on_ack,
        llm_caller=llm_caller,
    )
