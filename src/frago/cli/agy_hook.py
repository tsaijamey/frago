"""agy（Antigravity CLI）的 hook 方言垫片。

## 它为什么存在

frago 的规则引擎（``frago-core --engine``）说的是 Claude Code 那一套：从 stdin 收一条
JSON，凭 ``hook_event_name`` 判事件，把结论打成 ``hookSpecificOutput``。agy 的
``hooks.json`` 收发的却是另一套——入参 camelCase（``conversationId``、``toolCall.name``），
出参按事件分成 ``injectSteps``、``decision``、``{}`` 三种形状。

两套方言之间不重建引擎（那是 Rust，为一种 agent 去改它，代价与风险都不成比例），而是在
中间放这一层薄垫片：把 agy 的话翻成引擎听得懂的，再把引擎的回答翻回 agy 的形状。垫片
**只搬字段，不重写任何规则**——命中与否仍由引擎里那套规则说了算。

## 三处翻译

1. **信封字段**：``conversationId`` → ``session_id``、``transcriptPath`` → ``transcript_path``、
   ``workspacePaths[0]`` → ``cwd``。PreInvocation 上还要多备两样——本轮用户那句话与前面
   几轮的提要，agy 的载荷里都没有，得回读一次转录（见 :func:`translate_input`）。
2. **工具名与参数键**：引擎的规则写在 Claude Code 的词表里（``Bash`` / ``Read`` / ``Grep``…），
   agy 报的却是 ``run_command`` / ``view_file`` / ``grep_search``。名字不翻，规则一条都命中
   不了（2026-10-14 实测：``tool_name=run_command`` 喂进引擎，rm 那条规则纹丝不动；换成
   ``Bash`` 立刻拦下）。参数键同理，agy 的 shell 命令在 ``args.CommandLine``，引擎认的是
   ``tool_input.command``。
3. **出参**：SessionStart 的 ``additionalContext`` → ``{"injectSteps":[{"systemMessage":
   {"systemMessage":…}}]}``；PreInvocation 的同一份上下文 → ``{"injectSteps":
   [{"ephemeralMessage":…}]}``（每轮一次性，理由见 :func:`translate_output`）；PreToolUse
   的 ``permissionDecision``/``permissionDecisionReason`` → ``{"decision":…,"reason":…}``；
   PostToolUse、Stop 与一切不认识的事件 → ``{}``。
   **PreToolUse 无规则命中时交还默认权限（空 stdout + exit 0）。** 2026-12-11 在 agy v1.5.29
   实机核验：``{}`` 会被 agy 按无理由硬拒绝处理；``{"decision":"ask"}`` 在 v1.5.27+ 会导致
   无静态权限资源工具（如 ``update_steps``）在无头 ``-p``/自主模式下被 ``custom(tool:...)``
   误拒；``{"decision":"allow"}`` 会绕过 agy 自身权限系统；唯有空 stdout + ``exit 0`` 会真正
   将决定权交还 agy 默认权限流程（不误拒，且保留显式 ``deny``/``ask`` 规则拦截）。

## 认识的有五路

agy 有 SessionStart / PreToolUse / PostToolUse / PreInvocation / PostInvocation / Stop 六个
事件，引擎支持 SessionStart / UserPromptSubmit / PreToolUse / PostToolUse / Stop。五路一一
对应（见 :data:`EVENT_MAP`），其中 ``PreInvocation`` ↔ ``UserPromptSubmit`` 是**名字不同、
位置相同**的一对：两边都在"用户提交了、模型还没跑"这一刻触发，也都带注入能力。

**这一路 2026-10-14 才接上，接之前它是漏的。** 当时只把名字完全一样的四个接上了，还在
这里写过一句"``PreInvocation`` 引擎不认——这是降级，不是遗漏"。那句话是错的：引擎认这一路，
它就是 ``UserPromptSubmit``，而轻量 ai 的每轮复核**只挂在这一路上**。漏掉它的那几天，agy
会话里那套判读一次都没跑过，而表面上一切正常（开场有注入、动手有拦截），要不是用户看见
工作台上 Hooks 那一档是 0，没人会发现。

引擎真没有对端的是 ``PostInvocation``——它唯一的作用是强制续跑，引擎没有对应语义。

## 失败时的降级

垫片夹在 agy 与引擎之间，它一出错，规则就静默失效。任何一步失败（stdin 读不动、引擎不在、
引擎吐的不是 JSON）都记日志，并按事件给一个**不改变 agy 行为**的答复：PreToolUse 回
``{"decision":"ask"}``（交回 agy 自己的权限流程），其余回 ``{}``。NEVER 因为垫片坏了而硬放行
一次工具调用——``ask`` 是"我不管，按你的规矩来"，``allow`` 才是"放行"，两者天差地别。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
from typing import Any

import click

from frago.init.hook_timing import build_engine_event_map

logger = logging.getLogger(__name__)

#: agy 工具名 → 引擎（Claude Code 词表）工具名。
#:
#: 只收引擎规则真正点名过、或四类基本操作对应的那几个。名字不在表里的一律**原样透传**——
#: 透传至少让"按名字精确匹配"的规则还有机会命中，凭空给一个不认识的名字编一个 Claude Code
#: 名字，只会让规则认错工具、拦错东西。
TOOL_NAME_MAP: dict[str, str] = {
    "run_command": "Bash",
    "read_file": "Read",
    "view_file": "Read",
    "multimodal_view_file": "Read",
    "write_file": "Write",
    "write_to_file": "Write",
    "create_file": "Write",
    "edit_file": "Edit",
    "replace_file_content": "Edit",
    "multi_replace_file_content": "Edit",
    "grep_search": "Grep",
    "code_search": "Grep",
    "list_dir": "LS",
    "search_web": "WebSearch",
    "read_url": "WebFetch",
    "invoke_subagent": "Agent",
}

#: 引擎侧工具名 → {agy 参数键: 引擎参数键}。
#:
#: 引擎的规则读 ``tool_input.command`` 这类 Claude Code 的参数名，而 agy 把 shell 命令放在
#: ``CommandLine``（首字母大写）。表里没有的工具，参数**原样透传**；表里有的，**只搬表里
#: 列出的键**——agy 每个工具都额外塞 ``toolAction`` / ``toolSummary`` 两个给人看的键，它们
#: 不是工具参数，留着只会污染引擎看到的输入。
ARG_KEY_MAP: dict[str, dict[str, str]] = {
    "Bash": {"CommandLine": "command"},
    "Read": {"AbsolutePath": "file_path", "Path": "file_path"},
    "Write": {
        "AbsolutePath": "file_path",
        "Path": "file_path",
        "TargetFile": "file_path",
        "Content": "content",
        "CodeContent": "content",
    },
    "Edit": {
        "AbsolutePath": "file_path",
        "Path": "file_path",
        "TargetFile": "file_path",
    },
    "Grep": {"Query": "pattern"},
    "WebFetch": {"Url": "url"},
}

#: agy 事件 → 引擎事件（由 :mod:`frago.init.hook_timing` 的权威名字表导出）。
#:
#: 注意：``PreInvocation`` 在统一时机表里属于 ``model.pre``（``1x/model_call``，每次调模型前
#: 触发），而**不是** ``turn.submit``（``1x/turn``，agy 没有这一路）。这里把它借道映射到引擎
#: 的 ``UserPromptSubmit``，但必须在 :func:`translate_input` 里配合
#: :func:`frago.session.adapters.agy_records.review_context` 的 ``should_review`` 单轮门控，
#: 非本轮首拍时直接返回 ``{}`` 跳过引擎调用。
#: ``PostInvocation`` 属于 ``model.post``（仅用于强制续跑），引擎无对端故不收录。
EVENT_MAP: dict[str, str] = build_engine_event_map("agy")

#: 引擎 PreToolUse 的 ``permissionDecision`` → agy 的 ``decision``。
#:
#: ``defer``（暂停等外部集成）在 agy 里没有对端，翻成 ``ask``——最坏是多问用户一次，
#: 比放行安全。未知值保守折成 ``deny``，严禁放行未登记决策枚举。
VALID_DECISIONS: frozenset[str] = frozenset({"allow", "deny", "ask"})
DECISION_MAP: dict[str, str] = {
    "allow": "allow",
    "deny": "deny",
    "ask": "ask",
    "defer": "ask",
}

#: 按事件分档的引擎超时（秒）：常规同步事件收紧至 5s，PreInvocation（含轻量 AI 复核）保留 16s。
ENGINE_TIMEOUT_DEFAULT_SECONDS = 5
ENGINE_TIMEOUT_PRE_INVOCATION_SECONDS = 16
ENGINE_TIMEOUT_SECONDS = 18

#: 分层 fail-closed 下，安全门暂不可用时允许自救排障的纯只读工具白名单。
READONLY_FAIL_CLOSED_ALLOWLIST: frozenset[str] = frozenset(
    {
        "read_file",
        "view_file",
        "multimodal_view_file",
        "grep_search",
        "code_search",
        "find_by_name",
        "list_dir",
        "command_status",
        "manage_task",
        "update_steps",
        "Read",
        "Grep",
        "Glob",
        "LS",
    }
)

_EMPLOYEE_ID_TAG_RE = re.compile(r'<frago-employee\b[^>]*\bid="([^"]+)"')
_HOOK_ERROR_LOG_PATH = None  # resolved dynamically via Path.home() / ".frago" / "hook-errors.log"
_HEADLESS_MANAGED_ENV_KEYS: tuple[str, ...] = (
    "FRAGO_LAUNCH_HANDLE",
    "FRAGO_CONV_KEY",
    "FRAGO_AGENT_ROLE",
    "FRAGO_SESSION_ORIGIN",
    "FRAGO_EMPLOYEE_ID",
    "FRAGO_PA",
)


def _is_headless_managed_session() -> bool:
    """判断当前进程是否运行在 Frago 无头受管会话（tmux/worker/schedule/channel/employee）中。"""
    return any((os.environ.get(key) or "").strip() for key in _HEADLESS_MANAGED_ENV_KEYS)


class _EngineCallResult(dict[str, Any]):
    """引擎调用结构化结果：既是 dict（兼容既有消费方），又显式区分正常无命中与引擎故障。"""

    def __init__(
        self,
        data: dict[str, Any] | None = None,
        *,
        ok: bool = True,
        failure_kind: str | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(data or {})
        self.ok = ok
        self.failure_kind = failure_kind
        self.detail = detail

    @property
    def data(self) -> dict[str, Any]:
        return dict(self)


def _fail_closed_mode() -> str:
    """读取分层 fail-closed 开关：默认 ``tiered``，可选 ``strict`` 或 ``off``。"""
    raw = (os.environ.get("FRAGO_AGY_HOOK_FAIL_CLOSED_MODE") or "tiered").strip().lower()
    if raw in ("tiered", "strict", "off"):
        return raw
    return "tiered"


def _timeout_for_event(event_or_engine_event: str | None) -> int:
    if event_or_engine_event in ("PreInvocation", "UserPromptSubmit"):
        return ENGINE_TIMEOUT_PRE_INVOCATION_SECONDS
    return ENGINE_TIMEOUT_DEFAULT_SECONDS


def _hook_error_log_path() -> Any:
    from pathlib import Path

    if _HOOK_ERROR_LOG_PATH is not None:
        return Path(_HOOK_ERROR_LOG_PATH)
    return Path.home() / ".frago" / "hook-errors.log"


def _log_hook_error(message: str) -> None:
    """将脱敏后的安全门故障记录追加至 ~/.frago/hook-errors.log（永不抛异常、永不落明文凭据）。"""
    try:
        from datetime import datetime

        from frago.security.redaction import redact_string

        safe_msg = redact_string(str(message))
        log_path = _hook_error_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {safe_msg}\n")
    except Exception:  # noqa: BLE001
        pass


def _is_readonly_tool(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    call = payload.get("toolCall") or {}
    if not isinstance(call, dict):
        return False
    raw_name = str(call.get("name") or "").strip()
    if not raw_name:
        return False
    engine_name = TOOL_NAME_MAP.get(raw_name, raw_name)
    return raw_name in READONLY_FAIL_CLOSED_ALLOWLIST or engine_name in READONLY_FAIL_CLOSED_ALLOWLIST


def _fail_closed_pre_tool_response(
    payload: dict[str, Any] | None,
    failure_kind: str,
) -> dict[str, Any]:
    """安全门引擎不可用时的分层 fail-closed 决策（严禁在原因正文里回显原始命令参数）。"""
    mode = _fail_closed_mode()
    if mode == "off":
        _log_hook_error(f"PreToolUse engine failure ({failure_kind}) bypassed (mode=off)")
        return {}

    raw_tool = ""
    if isinstance(payload, dict) and isinstance(payload.get("toolCall"), dict):
        raw_tool = str(payload["toolCall"].get("name") or "").strip()

    if mode == "tiered" and _is_readonly_tool(payload):
        _log_hook_error(
            f"PreToolUse engine failure ({failure_kind}) allowed readonly tool={raw_tool or 'unknown'} (mode=tiered)"
        )
        return {}

    _log_hook_error(
        f"PreToolUse engine failure ({failure_kind}) DENIED tool={raw_tool or 'unknown'} (mode={mode})"
    )
    return {
        "decision": "deny",
        "reason": (
            f"【安全门暂不可用·已阻断】安全门引擎当前暂不可用（原因：{failure_kind}），"
            "已保护性阻断本次高风险操作以防绕过安全检查。"
            "可使用只读排障工具核查 ~/.frago/hook-errors.log 与安全门状态，恢复后重试。"
        ),
    }


def _detect_employee_session(payload: dict[str, Any]) -> str | None:
    """识别当前 hook 事件所在的会话是否属于绑定了 `<frago-employee>` 的 Employee 主会话。"""
    for key in ("prompt", "userPrompt", "text"):
        val = payload.get(key)
        if isinstance(val, str) and "<frago-employee" in val:
            m = _EMPLOYEE_ID_TAG_RE.search(val)
            if m and m.group(1).strip():
                return m.group(1).strip()

    conversation_id = payload.get("conversationId") or payload.get("session_id")
    transcript_path = payload.get("transcriptPath") or payload.get("transcript_path")
    tp_str = transcript_path if isinstance(transcript_path, str) and transcript_path.strip() else None
    cid_str = conversation_id if isinstance(conversation_id, str) and conversation_id.strip() else None

    # 极速路径：若当前进程环境已由 TmuxAgentSession 显式声明员工身份（非 worker），
    # 直接采用并避免在 SessionStart 尚未落盘 transcript 时冷导入 agy_records / session_index。
    env_emp = (os.environ.get("FRAGO_EMPLOYEE_ID") or "").strip()
    if env_emp and (os.environ.get("FRAGO_AGENT_ROLE") or "").strip() != "worker":
        return env_emp

    # 若既无 transcript 文件落盘也无 conversation_id，直接返回 None，免去冷导入。
    if tp_str is not None and not os.path.isfile(tp_str):
        return None
    if tp_str is None and cid_str is None:
        return None

    from frago.session.adapters.agy_records import detect_employee_id

    return detect_employee_id(tp_str, cid_str)


def _translate_args(engine_tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """把 agy 的工具参数翻成引擎认的参数名。"""
    mapping = ARG_KEY_MAP.get(engine_tool)
    if not mapping:
        return dict(args)
    return {mapping[k]: v for k, v in args.items() if k in mapping}


def translate_input(payload: dict[str, Any], event: str) -> dict[str, Any]:
    """agy 的入参 → 引擎的入参。

    ``event`` 来自 ``--event``（agy 的 hooks.json 里逐个事件写死），不指望它在 stdin 里
    ——agy 的 payload 里根本没有事件名字段。

    **事件名要过一遍 :data:`EVENT_MAP`。** 引擎凭 ``hook_event_name`` 去挑该跑哪一套规则，
    喂它 agy 的名字（``PreInvocation``）它会一条都不认识，规则与复核双双静默不跑。
    """
    out: dict[str, Any] = {"hook_event_name": EVENT_MAP.get(event, event)}

    conversation_id = payload.get("conversationId")
    if conversation_id:
        out["session_id"] = conversation_id
    transcript_path = payload.get("transcriptPath")
    if transcript_path:
        out["transcript_path"] = transcript_path
    workspace_paths = payload.get("workspacePaths") or []
    if workspace_paths:
        out["cwd"] = workspace_paths[0]

    if event in ("PreToolUse", "PostToolUse"):
        call = payload.get("toolCall") or {}
        raw_name = call.get("name") or ""
        engine_name = TOOL_NAME_MAP.get(raw_name, raw_name)
        out["tool_name"] = engine_name
        out["tool_input"] = _translate_args(engine_name, call.get("args") or {})
        # PostToolUse 才带 error；引擎拿它判"这一步是成功还是失败"。
        if "error" in payload:
            out["tool_response"] = {"error": payload.get("error") or ""}

    if event == "SessionStart":
        out["source"] = payload.get("source") or "startup"

    if event == "PreInvocation":
        # agy 这一路**不带用户那句话**（它的载荷只有 invocationNum / initialNumSteps 加
        # 几个公共字段），而引擎判"用户到底要什么"正需要它。转录里有——提交先于模型调用
        # 落盘。故这里回读一次转录，把那句话与前面几轮的提要一并递过去（见
        # ``agy_records.review_context``）。
        #
        # **只在每轮首拍调引擎，其余步骤直接返回空对象 ``{}``。** agy 的 ``PreInvocation``
        # 每次调模型都触发（实测一轮 5～12 次），而引擎的 ``UserPromptSubmit`` 在 claude
        # 那边一轮只触发一次。若非首拍仍把 ``hook_event_name="UserPromptSubmit"`` 送进引擎，
        # 即使不递 ``prompt`` 跳过了轻量 AI，所有不依赖 ``prompt`` 的常驻 ``UserPromptSubmit``
        # 规则仍会在每一步工具结果后面注入一张钩子卡片。因此 ``should_review`` 为假时直接返回
        # ``{}``，由 :func:`run` 跳过 ``_call_engine``，严格保证 ``UserPromptSubmit`` 一轮只
        # 在用户提交后的首拍触发一次。
        #
        # 读不出转录时 ``should_review`` 为真（见 ``review_context``），引擎退化成"只有规则、
        # 没有复核"，而**瞎猜一句喂过去比不喂坏得多**。
        from frago.session.adapters.agy_records import review_context

        prompt, recent, should_review = review_context(
            transcript_path, conversation_id if isinstance(conversation_id, str) else None
        )
        if not should_review:
            return {}
        if prompt:
            out["prompt"] = prompt
        if recent:
            out["recent_turns"] = recent

    emp_id = _detect_employee_session(payload)
    if emp_id:
        out["employee_id"] = emp_id

    return out


def translate_output(event: str, engine_response: dict[str, Any]) -> dict[str, Any]:
    """引擎的出参 → agy 的出参。

    PreToolUse 仅在引擎给出显式 ``permissionDecision``（``deny`` / ``ask`` / ``defer`` / ``allow``）
    时输出 ``{"decision": ..., "reason": ...}``；当引擎无意见（无命中规则）时返回 ``{}``，
    由 :func:`run` 以空 stdout + ``exit 0`` 交还 agy 自身默认权限流程：
    - 不能输出 ``{}`` JSON：agy v1.5.29 仍将缺 ``decision`` 的 JSON 对象按硬拒绝处理；
    - 不能无差别回 ``{"decision": "ask"}``：agy v1.5.27+ 对无静态权限资源工具（如 ``update_steps``）
      收到 ``ask`` 会强制要求 ``custom(tool:...)`` 审批，导致无头 ``-p``/自主运行误拒；
    - 不能回 ``{"decision": "allow"}``：那会覆盖并静默关掉 agy 自己的权限系统。
    """
    specific = (engine_response or {}).get("hookSpecificOutput") or {}

    if event == "SessionStart":
        context = specific.get("additionalContext")
        if not context:
            return {}
        return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}

    if event == "PreInvocation":
        context = specific.get("additionalContext")
        if not context:
            return {}
        # 用 ``ephemeralMessage`` 而不是 ``systemMessage``：轻量 ai 这一趟说的是**这一轮**
        # 该怎么答，说完就该走。agy 的 ``systemMessage`` 会常驻在对话轨迹里跨轮累积，
        # 每轮一份，十几轮下来就是上万字的污染，而人一句都读不到（它不在回复里）。
        # claude 那边的 UserPromptSubmit 注入同样是每轮一次性的，这里与它对齐。
        return {"injectSteps": [{"ephemeralMessage": context}]}

    if event == "PreToolUse":
        decision = specific.get("permissionDecision")
        # 引擎把"为什么"放在 permissionDecisionReason，把规则全文放在 additionalContext；
        # agy 的 PreToolUse 只有一个 reason 栏，两者都并进它。
        reason = "\n\n".join(
            part
            for part in (
                specific.get("permissionDecisionReason"),
                specific.get("additionalContext"),
            )
            if part
        )
        if not decision and not reason:
            return {}
        if decision:
            mapped = DECISION_MAP.get(str(decision).strip().lower())
            resolved_decision = mapped if mapped in VALID_DECISIONS else "deny"
        elif _is_headless_managed_session():
            # 无头受管会话中，引擎仅返回 additionalContext（无显式 permissionDecision）的纯提示类
            # PreToolUse 绝不能静默折算为 ask——agy 收到 ask 会弹出 TUI 审批菜单导致无人值守会话
            # 僵死 30 分钟；返回 {}（由 run() 以空 stdout + exit 0 交还默认权限流程）彻底杜绝误弹。
            logger.debug(
                "agy-hook: 无头受管会话跳过纯提示类 PreToolUse 的 ask 折算（避免弹窗僵死）"
            )
            return {}
        else:
            resolved_decision = "ask"
        out: dict[str, Any] = {
            "decision": resolved_decision,
        }
        if reason:
            out["reason"] = reason
        return out

    # PostToolUse / Stop：引擎这两路只回 {}，agy 也只认 {}。
    # 引擎将来若在 PostToolUse 上回 additionalContext，agy 没有承接它的栏位——静默丢弃，
    # 记一条日志，好过假装注入了。
    if specific.get("additionalContext"):
        logger.debug("agy-hook: %s 的 additionalContext 无处安放，丢弃", event)
    return {}


def _call_engine(
    engine_payload: dict[str, Any],
    *,
    event: str | None = None,
) -> _EngineCallResult:
    """把一条事件喂给 ``frago-core --engine``，返回结构化 ``_EngineCallResult``。"""
    from frago.init.hook_binary import get_engine_argv, get_hook_binary_path

    try:
        argv = [get_hook_binary_path(), *get_engine_argv()]
    except Exception as exc:  # noqa: BLE001
        logger.warning("agy-hook: 找不到引擎二进制，触发安全门故障处理", exc_info=True)
        _log_hook_error(f"missing_binary: {type(exc).__name__}")
        return _EngineCallResult({}, ok=False, failure_kind="missing_binary", detail=type(exc).__name__)

    env = dict(os.environ)
    env.setdefault("FRAGO_HARNESS", "agy")
    sid = engine_payload.get("session_id")
    if isinstance(sid, str) and sid and not env.get("FRAGO_SESSION_ID"):
        env["FRAGO_SESSION_ID"] = sid
    prompt = engine_payload.get("prompt")
    if isinstance(prompt, str) and prompt:
        env["FRAGO_HOOK_PROMPT"] = prompt
    emp_id = engine_payload.get("employee_id")
    if not (isinstance(emp_id, str) and emp_id.strip()):
        emp_id = _detect_employee_session(engine_payload)
    if isinstance(emp_id, str) and emp_id.strip():
        clean_emp = emp_id.strip()
        existing_emp = (env.get("FRAGO_EMPLOYEE_ID") or "").strip()
        existing_role_type = (env.get("FRAGO_EMPLOYEE_ROLE_TYPE") or "").strip()
        env["FRAGO_EMPLOYEE_ID"] = clean_emp
        env["FRAGO_AGENT_ROLE"] = "employee"
        engine_payload.setdefault("employee_id", clean_emp)
        if existing_emp == clean_emp and existing_role_type:
            emp_role_type: str | None = existing_role_type
        else:
            try:
                from frago.employee.service import resolve_employee_role_type

                emp_role_type = resolve_employee_role_type(clean_emp)
            except Exception:
                emp_role_type = None
        if emp_role_type:
            env["FRAGO_EMPLOYEE_ROLE_TYPE"] = emp_role_type
        else:
            env.pop("FRAGO_EMPLOYEE_ROLE_TYPE", None)

    timeout_s = _timeout_for_event(event or str(engine_payload.get("hook_event_name") or ""))
    try:
        result = subprocess.run(
            argv,
            input=json.dumps(engine_payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired:
        logger.warning("agy-hook: 引擎超时（%ss）", timeout_s, exc_info=True)
        _log_hook_error(f"timeout after {timeout_s}s on {event or engine_payload.get('hook_event_name')}")
        return _EngineCallResult({}, ok=False, failure_kind="timeout", detail=f"timeout_{timeout_s}s")
    except OSError as exc:
        logger.warning("agy-hook: 引擎拉起失败", exc_info=True)
        _log_hook_error(f"missing_binary/oserror: {type(exc).__name__}")
        return _EngineCallResult({}, ok=False, failure_kind="missing_binary", detail=type(exc).__name__)

    if result.returncode != 0:
        logger.warning("agy-hook: 引擎退出码 %s", result.returncode)
        _log_hook_error(f"nonzero_exit rc={result.returncode}")
        return _EngineCallResult(
            {}, ok=False, failure_kind="nonzero_exit", detail=f"rc={result.returncode}"
        )

    if not result.stdout.strip():
        logger.warning("agy-hook: 引擎返回空输出")
        _log_hook_error("empty_output rc=0")
        return _EngineCallResult({}, ok=False, failure_kind="empty_output", detail="empty_stdout")

    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.warning("agy-hook: 引擎吐的不是 JSON", exc_info=True)
        _log_hook_error("invalid_json from engine stdout")
        return _EngineCallResult({}, ok=False, failure_kind="invalid_json", detail="json_decode_error")
    if not isinstance(parsed, dict):
        _log_hook_error("invalid_json: engine stdout is not a JSON object")
        return _EngineCallResult({}, ok=False, failure_kind="invalid_json", detail="non_object_json")
    return _EngineCallResult(parsed, ok=True)


def _bind_launch_handle(payload: dict[str, Any]) -> None:
    """在 SessionStart / PreInvocation 第一时间把 tmux 注入的启动把手绑到本场 agy 会话编号。

    agy 的 ``conversation_summaries.db`` 在首轮连续调用工具时可能滞后 60~95 秒才落盘，
    但 ``SessionStart`` / ``PreInvocation`` 钩子在会话建好后数秒内即由 agy 子进程触发，
    且继承了 tmux 注入的 ``FRAGO_LAUNCH_HANDLE``。在此直接落盘绑定，WebUI 与驱动即可
    秒级认领，无需苦等摘要库刷新。一旦该把手已有绑定（如本会话后续再派生子进程继承了
    同一环境变量），绝不覆盖。
    """
    handle = (os.environ.get("FRAGO_LAUNCH_HANDLE") or "").strip()
    if not handle:
        return
    cid = payload.get("conversationId")
    if not isinstance(cid, str) or not cid.strip():
        return
    cid = cid.strip()
    from frago.session import agy_store

    if agy_store.get_binding(handle) is not None:
        return
    if cid in agy_store.bound_session_ids():
        return
    workspaces = payload.get("workspacePaths") or []
    cwd = (
        workspaces[0]
        if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], str)
        else os.getcwd()
    )
    if not agy_store.put_binding(handle, cid, cwd):
        return
    # Top-1 占位句柄原子闭合：一旦 handle 认领到真实 canonical conversationId，
    # 立即将占位句柄上的元数据迁移至真实会话并将旧占位句柄闭合为 cancelled (superseded_by_canonical)。
    if handle != cid:
        with contextlib.suppress(Exception):
            from frago.session.service import can_write_ontology_store, get_default_session_service

            svc = get_default_session_service()
            if can_write_ontology_store(svc):
                svc.reconcile_placeholder_handle(
                    handle_id=handle,
                    canonical_session_id=cid,
                    agent_kernel="agy",
                    cwd=cwd,
                )
    if not handle.startswith("webui-"):
        with contextlib.suppress(Exception):
            from frago.session.session_origin import record_attributed_dispatch

            record_attributed_dispatch(
                cid,
                agent_type="agy",
                cwd=cwd,
                handle=handle,
            )


def _record_launch_relation(payload: dict[str, Any]) -> None:
    """把「这场 agy 会话是从哪场会话里起来的」记进会话关系账。

    **这是 agy 自建会话唯一能被认出来的时刻。** agy 自己新建的会话（``agy -p`` 那种）
    不经过 frago 的任何一条起会话的路，事后也没有地方能查它属于谁：agy 的转录里没有
    父会话字段，它的 conversations 库里 parent_references 表也是空的（2026-10-16 实测）。
    唯一握得住的是**它起来的那一瞬**——它的进程继承着发起方的环境，发起方若是一场会话，
    那个编号就在环境里（claude 自注入 ``CLAUDE_CODE_SESSION_ID``，内核每条命令带
    ``FRAGO_SESSION_ID``，frago 起的会话由 tmux 那一侧注入 ``FRAGO_SESSION_ID``）。

    认不出父亲、或者认出来的就是本场自己，都不记：前者是人在终端里直接敲的 agy，没有
    派人；后者说明这一场是 frago 起的、身份由自己那一侧声明，父子关系由派活那一刻记。
    """
    child = payload.get("conversationId")
    if not isinstance(child, str) or not child.strip():
        return
    child = child.strip()
    handle = (os.environ.get("FRAGO_LAUNCH_HANDLE") or "").strip()
    if handle:
        from frago.session import agy_store

        if handle == child or agy_store.get_binding(handle) == child:
            # 本会话正是由 TmuxAgentSession 注入 FRAGO_LAUNCH_HANDLE 拉起的主体会话，
            # 其派活归属已在 _bind_launch_handle 或驱动认领时按 handle 落账，此处不重复记。
            return

    from frago.session.session_origin import parent_from_env, record_relation

    parent = parent_from_env()
    if parent is None or parent in (child, handle):
        return
    workspace = payload.get("workspacePaths") or []
    record_relation(
        kind="dispatch",
        child_session_id=child,
        parent_session_id=parent,
        agent_type="agy",
        cwd=workspace[0] if workspace else "",
    )


_STALE_CALLBACK_POINTER_RE = re.compile(
    r"(?m)^[^\n]*`session callback-claim --for-hook`[^\n]*\n?"
)


def _hitchhike_callback_inbox(
    engine_payload: dict[str, Any] | None,
    engine_response: dict[str, Any],
) -> dict[str, Any]:
    """在 agy PreInvocation 首包门控里原子认领 ``CallbackInbox`` 就绪回执并合并进 ``additionalContext``。"""
    if not engine_payload:
        return engine_response
    resp = dict(engine_response or {})
    specific = dict(resp.get("hookSpecificOutput") or {})
    existing = specific.get("additionalContext")
    if isinstance(existing, str):
        existing = _STALE_CALLBACK_POINTER_RE.sub("", existing).strip()
    else:
        existing = ""

    sid = engine_payload.get("session_id")
    if isinstance(sid, str) and sid.strip() and "<frago-async-callbacks" not in existing:
        try:
            from frago.session import async_dispatch

            clean_sid = sid.strip()
            if async_dispatch.list_callback_inbox_jobs(clean_sid, states=("queued", "delivering")):
                claimed = async_dispatch.claim_ready_callbacks_for_session(
                    clean_sid,
                    delivery_channel="hook_piggyback",
                    debounce_ms=0,
                )
                if claimed:
                    try:
                        batch = async_dispatch.format_callback_batch_prompt(
                            claimed,
                            delivery="turn-submit-hitchhike",
                            max_chars=async_dispatch.CALLBACK_HOOK_MAX_CHARS,
                        )
                    except Exception as exc:  # noqa: BLE001
                        async_dispatch.finalize_claimed_callbacks(
                            clean_sid, claimed, success=False, reason=str(exc)
                        )
                    else:
                        if batch:
                            existing = f"{batch}\n\n{existing}" if existing else batch
                        async_dispatch.finalize_claimed_callbacks(clean_sid, claimed, success=True)
        except Exception:  # noqa: BLE001
            logger.debug("agy-hook: CallbackInbox hitchhike 失败", exc_info=True)

    if existing:
        specific["additionalContext"] = existing
        resp["hookSpecificOutput"] = specific
    elif "additionalContext" in specific:
        specific.pop("additionalContext", None)
        resp["hookSpecificOutput"] = specific
    return resp


def run(event: str) -> int:
    """读一条 agy 事件、翻过去、问引擎、翻回来、打在 stdout。永远返回 0。"""
    payload: dict[str, Any] | None = None
    try:
        raw = sys.stdin.read()
        if raw.strip():
            try:
                parsed = json.loads(raw)
                payload = parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                logger.warning("agy-hook: stdin 不是 JSON，本轮无规则", exc_info=True)

        if payload is not None and event in ("SessionStart", "PreInvocation"):
            with contextlib.suppress(Exception):
                _bind_launch_handle(payload)

        if payload is not None and event == "SessionStart":
            with contextlib.suppress(Exception):  # 记账失败不该挡住 hook 的答复
                _record_launch_relation(payload)

        # 读不出事件或引擎正常无意见时：PreToolUse 不向 stdout 打印 `{}`（agy v1.5.29 将 `{}`
        # 视为无理由硬拒绝，而空 stdout + exit 0 才会将决定权交还 agy 默认权限流程）。
        engine_payload = translate_input(payload, event) if payload else None
        engine_response = _call_engine(engine_payload) if engine_payload else {}
        if (
            event == "PreToolUse"
            and isinstance(engine_response, _EngineCallResult)
            and not engine_response.ok
        ):
            out = _fail_closed_pre_tool_response(
                payload, engine_response.failure_kind or "engine_error"
            )
            if not out:
                return 0
            click.echo(json.dumps(out, ensure_ascii=False))
            return 0

        if event == "PreInvocation" and engine_payload:
            engine_response = _hitchhike_callback_inbox(engine_payload, engine_response)
        out = translate_output(event, engine_response)
        if event == "PreToolUse" and not out:
            return 0
        click.echo(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001 — 顶层封口：永不崩溃，异常落日志并按分层策略降级
        logger.warning("agy-hook: 顶层未捕获异常", exc_info=True)
        _log_hook_error(f"unhandled_exception on {event}: {type(exc).__name__}")
        if event == "PreToolUse":
            out = _fail_closed_pre_tool_response(payload, "unhandled_exception")
            if not out:
                return 0
            click.echo(json.dumps(out, ensure_ascii=False))
            return 0
        click.echo(json.dumps({}, ensure_ascii=False))
        return 0


def run_fast_cli(args: list[str]) -> int:
    """极速入口：跳过 ``frago.cli.main`` 45+ 子命令导入，直接解析 ``--event`` 并执行。"""
    event: str | None = None
    if len(args) == 2 and args[0] == "--event" and args[1].strip():
        event = args[1].strip()
    elif len(args) == 1 and args[0].startswith("--event="):
        val = args[0].split("=", 1)[1].strip()
        if val:
            event = val
    if event is not None:
        return run(event)
    # 非常规参数组合退回完整 click 解析，保持 CLI 错误提示与帮助输出完全一致
    from frago.cli.main import cli

    cli(args=["agy-hook", *args], standalone_mode=True)
    return 0


@click.command("agy-hook")
@click.option(
    "--event",
    required=True,
    help=(
        "agy 事件名（SessionStart / PreInvocation / PreToolUse / PostToolUse / Stop），"
        "写进 hooks.json 的 command 里。"
    ),
)
def agy_hook(event: str) -> None:
    """agy 生命周期 hook 的垫片——由 agy 的 hooks.json 调用，不由人直接敲。

    agy 在事件发生时把一条 camelCase 的 JSON 喂进 stdin，本命令把它翻成引擎认的形状、
    问过 ``frago-core --engine``、再把回答翻回 agy 的形状打在 stdout 上。
    """
    raise SystemExit(run(event))
