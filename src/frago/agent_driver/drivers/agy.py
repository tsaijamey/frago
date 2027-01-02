"""agy (Antigravity CLI) TUI driver。

屏幕信号与启动行为全部来自 2026-10-13 在本机的真实 pane 实测（agy 1.0.6 起抓、
期间自升到 1.3.4）。取证样本与结论记在
``.claude/docs/spec-driven-plan/20261013-agy-agent-support/spec.md`` 的 Phase 0。

## 就绪、忙碌、答完三态长什么样

agy 的输入框**单独占一行**，那一行只有一个 ``>``；它的底下是一条暗色横线，再底下
是状态栏。三态靠状态栏与输入框的组合区分：

- **就绪** —— 状态栏是 ``? for shortcuts``，输入框那一行只有 ``>``。
- **忙碌** —— 状态栏换成 ``esc to cancel``，正文区出现 ``Generating`` 与转轮。
- **答完** —— 回到就绪那一屏，答案渲染在提问行下方。

判就绪 MUST 带上状态栏那半句。只认「有一行是裸 ``>``」是不够的：提交之后输入框
本来就是空的 ``>``，提问行也以 ``>`` 开头，这一条在忙碌中同样命中。

**没有灰色占位提示这道坑。** claude 在 2.1.282 之后空输入框里会显示一句暗色提示
（见 ``frago-dev/claude-ready-dim-placeholder``），读屏会把提示当成用户打的字。agy
的空输入框就是空的，故本 driver 不需要 ``ready_signal_ansi``。

## 判完成靠记录不靠读屏

agy 把每一轮写进 ``brain/<会话编号>/.system_generated/logs/transcript.jsonl``，那是
它的原生账本：用户那一轮是 ``USER_INPUT``，模型每一拍是 ``PLANNER_RESPONSE``（带
``tool_calls`` = 还要动手，带 ``content`` = 说完了）。这是权威判据，
``_completion_probe`` 走它；读屏只在还没认领会话编号时兜底。

这条路的来由是 opencode 那次的教训（``frago-dev/opencode-core-support-spec``）：
答完标记若在屏上常驻，纯读屏判完成会在第二轮刚提交时误判、把上一轮答案取回来；而
hook 注入的文本会在 TUI 屏上原样回显，屏幕增量抠答案必然混入注入内容。agy 有与
claude JSONL 同级的记录，故不把完成判定压在读屏上。

## 新目录有一道信任菜单

agy 对没进过的目录先弹 ``Do you trust the contents of this project?``（``> Yes, I
trust this folder`` 与 ``No, exit``）。这道菜单会挡在就绪信号前面—— ``open()`` 的
异常处理器要等就绪之后才跑，靠它救不了场。确认后的记录落在 agy 自己的日常配置
``~/.gemini/antigravity-cli/settings.json`` 的 ``trustedWorkspaces`` 数组里，没有
"只写 frago 自己目录"的落点可选。

故起会话前把它幂等写进去（``_ensure_workspace_trusted``）——用户主动在某目录跑
``frago agent`` 本就等于信任它。**只增 ``trustedWorkspaces`` 的一个元素，
``colorScheme`` 与 ``model`` 等其余键一个字节不动。**

driver **不代替用户按键**：菜单若还是弹出来（预写没生效），说明这一轮该由人接手，
``needs_input_signal`` 认下它，本次以 needs_input 收场并把末屏带给调用方。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from frago.agent_driver.driver import (
    AgentDriver,
    ColdStartSpec,
    CompletionVerdict,
    LaunchCtx,
    PaneMatcher,
    StartupBlockerRule,
    StartupReadinessSpec,
    register_driver,
)
from frago.agent_driver.prompt_carrier import (
    AGY_BLOCK_INLINE_MAX_CHARS as _AGY_BLOCK_INLINE_MAX_CHARS,
    AGY_BLOCK_INLINE_MAX_LINES as _AGY_BLOCK_INLINE_MAX_LINES,
    AGY_USER_INLINE_MAX_CHARS as _AGY_USER_INLINE_MAX_CHARS,
    AGY_USER_INLINE_MAX_LINES as _AGY_USER_INLINE_MAX_LINES,
    EMPLOYEE_BLOCK_RE as _EMPLOYEE_BLOCK_RE,
    LEADING_TAG_BLOCKS_RE as _LEADING_TAG_BLOCKS_RE,
    MAC_OPTION_TRIGGER_RE as _AGY_MAC_OPTION_TRIGGER_RE,
    PROMPT_SPOOL_TTL_S as _AGY_PROMPT_SPOOL_TTL_S,
    SKILL_BLOCK_RE as _SKILL_BLOCK_RE,
    prepare_agy_prompt as _prepare_agy_prompt,
    prompt_spool_dir as _common_prompt_spool_dir,
    prune_prompt_spool as _prune_agy_prompt_spool,
    sanitize_preview_line as _sanitize_agy_preview_line,
    spool_prompt_file as _common_spool_prompt_file,
)
from frago.agent_driver.tmux_session import TmuxAgentSession, TmuxSendError
from frago.agent_driver.transcript_source import JsonlTranscriptSource
from frago.compat import find_agy_cli
from frago.session import agy_store

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from frago.init.profile_manager import APIProfile

logger = logging.getLogger(__name__)

# 起会话时恒定携带的开关。与 claude 的 ``--dangerously-skip-permissions`` 是同一个
# 决定：frago 驱动的是无人值守会话，留着权限确认就等于让第一次写文件卡住整轮。
# 真人自己敲 agy 时这个开关不在。
_BASE_FLAGS = "--dangerously-skip-permissions"

# 状态栏与控制区。就绪态那条尾巴是 agy 自己的按键提示；忙碌态换成取消提示与底部转轮。
#
# 重要教训（12792dfe 实机排障）：
# 50 行 tmux 窗格的上方 40 余行是历史对话正文、Markdown 表格与折叠思考块（如
# ``○ Thought for 11s · ... before generating the final response.``），只有底部最后数行
# 才是输入框 ``>``、忙碌转轮 ``⣻  Generating...`` 与状态栏（``? for shortcuts`` /
# ``esc to cancel``）。若在整屏上跑大小写不敏感的 ``(?i)\bGenerating\b``，一旦思考摘要或
# 回复正文出现英文单词 ``generating``，整场会话就会被永久误判为忙碌：
#   - ``_submit`` 拒绝把提示词敲进输入框；
#   - ``_READY`` / ``_DONE`` 永不成立；
#   - 巡检的忙碌探针永远报忙。
# 故忙碌判定必须收敛到底部控制区（``_control_tail``），且只认真正的结构化忙碌信号
# （``esc to cancel`` 或首字母大写的 ``Generating...`` / ``Generating response``）。
_CONTROL_TAIL_LINES = 6
_SPINNER_TAIL_LINES = 20
_VIEW_HEADER_LINES = 4
_FOOTER_READY = PaneMatcher(name="agy-footer-ready", pattern=r"(?m)^.*\?\s+for\s+shortcuts")
_LIVE_SPINNER = re.compile(
    r"(?m:^(?!\s*○\s+Thought\b|\s*\|)[^\n]*\bGenerating(?:\.\.\.|…|\s+response\b))"
)
# agy 1.6.x 活跃盲文转轮状态行（如 ``⣯  Working...``、``⢿  5/6 steps · Running command... 3s``、
# ``⣯  ✓ 6/6 steps · Working...``）：当任务清单展开在转轮下方时，转轮可能位于距底 6~18 行处，
# 须在 _SPINNER_TAIL_LINES 窗口内识别，以免把真实执行中的会话误放行。
_BRAILLE_ACTIVE_SPINNER = re.compile(
    r"(?m)^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣯⣷⣟⡿⢿⣻⣽⣾]\s+"
    r"(?:[✓✔●○•]?\s*\d+/\d+\s+steps\s*·\s*)?"
    r"(?:Generating|Working|Thinking|Running|Searching|Reading|Writing|Editing|Executing|Waiting|Connecting)\b"
)
_ESC_CANCEL = re.compile(r"(?i:\besc\s+to\s+cancel\b)")
_BUSY = re.compile(
    r"(?i:\besc\s+to\s+cancel\b)"
    r"|(?m:^(?!\s*○\s+Thought\b|\s*\|)[^\n]*\bGenerating(?:\.\.\.|…|\s+response\b))"
)

# 输入框那一行：裸 ``>``，或 agy 1.6.x Auto 模式灰字占位框（仅在同时存在 ``? for shortcuts``
# 底部就绪栏时视为可交互空框，避免把真实执行中的 Auto 模式窗口误判为空闲）。
_INPUT_BOX = re.compile(r"(?m)^\s*>\s*$")
_AUTO_MODE_INPUT_BOX = re.compile(
    r"(?m)^\s*>\s+Auto\s+mode:\s+[^\n]*\(shift\+tab\s+to\s+cycle\)\s*$"
)

# agy 命令行补全/斜杠菜单浮层提示（如 ``No matches`` + ``↑/↓ Navigate · enter Select · tab Complete`` +
# ``esc to cancel``）：此浮层常驻底栏 ``esc to cancel``，但并非模型前台生成。
_AUTOCOMPLETE_POPUP_RE = re.compile(
    r"(?m)^\s*↑/↓\s+Navigate\s*·\s*enter\s+Select\s*·\s*tab\s+Complete\b"
)
_POPUP_DISMISS_SETTLE_DELAY_S = 0.2
_SURVEY_DISMISS_POLLS = 6
_OPTIONAL_SURVEY_RE = re.compile(
    r"(?im)^[ \t]*How['’]s the CLI experience so far\?[ \t]*Help us improve:[ \t]*\n"
    r"[ \t]*\[1\]\s+Good\s+\[2\]\s+Fine\s+\[3\]\s+Bad\s+\[0\]\s+Skip[ \t]*$"
)

# 非目标单栏对话视图标识（PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1）：
# 1. Agent View 分栏标识严格收敛至顶部标题区（前 4 非空行）与底部状态栏（后 6 非空行），
#    严禁全屏扫描以免助手回复正文引用「◆ Agent View │ ◆ New conversation」触发误拦；
# 2. ``◆ New conversation`` 新建欢迎屏标识仅在顶部标题区且行尾无正文续写时生效，
#    且仅在 ``had_baseline=True``（已有历史记录的老对话）时拦截，确保全新裸起冷启动零回归。
_AGENT_VIEW_HEADER_RE = re.compile(r"(?m)^\s*◆\s+Agent\s+View\b")
_AGENT_VIEW_FOOTER_RE = re.compile(r"(?m)\?\s+all\s+keys\s*·\s*alt\+\[\s+list")
_AGENT_VIEW_SPLIT_RE = re.compile(
    r"(?m)(?:^\s*◆\s+Agent\s+View\b|\?\s+all\s+keys\s*·\s*alt\+\[\s+list)"
)
_NEW_CONVERSATION_HEADER_RE = re.compile(
    r"(?m)^\s*(?:[^•●○▸\-\*\n]*│\s*)?◆\s+New\s+conversation\s*$"
)
_VIEW_DRIFT_SETTLE_POLLS = 3
_VIEW_DRIFT_SETTLE_INTERVAL_S = 0.2
# 冷启动首轮投喂前稳态复核间隔：agy 打印 CLI ready 后 loadCodeAssist / fetchAvailableModels
# 仍在异步初始化，极短复核一次窗格可拦截刚启动就抢跑漂移进 Agent View 的场景，且不拦截 ◆ New conversation。
_COLD_START_SETTLE_DELAY_S = 0.25


def _header_head(pane: str, lines: int = _VIEW_HEADER_LINES) -> str:
    """截取 agy 终端顶部标题区（前 ``lines`` 个非空行），隔离下方对话正文。"""
    if not pane:
        return ""
    non_empty = [ln for ln in pane.splitlines() if ln.strip()]
    if not non_empty:
        return ""
    return "\n".join(non_empty[:lines])


def is_agent_view_split(pane: str) -> bool:
    """判断 agy 终端是否处于左侧分栏「Agent View」视图（仅核验顶部标题区与底部状态栏）。"""
    if not pane:
        return False
    return bool(
        _AGENT_VIEW_HEADER_RE.search(_header_head(pane))
        or _AGENT_VIEW_FOOTER_RE.search(_control_tail(pane))
    )


def is_view_drifted(pane: str, *, had_baseline: bool = False) -> bool:
    """判断 agy 终端是否已偏离目标单栏对话视图。

    - 顶部标题区或底部状态栏命中分栏标识（``◆ Agent View`` / ``? all keys · alt+[ list``）恒为偏离；
    - 已有历史记录基线（``had_baseline=True``）且顶部标题区停留在 ``◆ New conversation`` 欢迎屏，
      亦判为偏离；回复正文里引用该字样绝不误判。
    """
    if is_agent_view_split(pane):
        return True
    if not had_baseline or not pane:
        return False
    return bool(_NEW_CONVERSATION_HEADER_RE.search(_header_head(pane)))


def _control_tail(pane: str, lines: int = _CONTROL_TAIL_LINES) -> str:
    """截取 agy 终端底部控制区（最后 ``lines`` 个非空行：状态栏 + 输入框 + 实时转轮）。

    过滤上方历史对话区与 ``○ Thought for ...`` 折叠思考摘要，阻断正文散文词汇污染状态机。
    """
    if not pane:
        return ""
    non_empty = [ln for ln in pane.splitlines() if ln.strip()]
    if not non_empty:
        return ""
    return "\n".join(non_empty[-lines:])


class _AgyReady:
    """就绪 = 状态栏在就绪态 **且** 底部控制区没有忙碌标记 **且** 未切入 Agent View 分栏。

    只看输入框的话，忙碌中那一拍同样命中（输入框本来就空着），提示词会在模型还在
    干活时被投进去。状态栏那一句才是三态真正的分界；同时必须排除明确的分栏视图，
    但不拦截 ``◆ New conversation``，确保全新裸起会话冷启动零回归。
    可跳过的满意度调研也会显示就绪栏；由 _submit 前置确认实际输入框后才投喂。
    """

    name = "agy-ready"

    def matches(self, text: str) -> bool:
        if is_agent_view_split(text):
            return False
        tail = _control_tail(text)
        return _FOOTER_READY.matches(tail) and not is_terminal_busy(text)


_READY = _AgyReady()


class _AgyDone:
    """读屏退路的完成判定：就绪那一屏回来了即视为答完。

    与就绪同一个判据是有意的——探针失灵时宁可让本轮以超时收场（超时带着末屏、
    看得出发生了什么），也不要因为判早了把一屏 TUI 装饰当答案返回。就绪那一屏
    只在"模型没在干活"时出现，作为退路足够严。
    """

    name = "agy-done"

    def matches(self, text: str) -> bool:
        return _READY.matches(text)


_DONE = _AgyDone()

# 需要真人介入的门。只认带明确失败语义的组合——裸 ``login`` / ``sign in`` 会出现在
# 启动横幅与答案正文里，claude 与 codex 两侧都为此误判过。
#
# 同时必须收敛到底部控制/弹窗区域并隔离正文散文/思考块/表格：
# - 在非就绪屏（如启动期 TRUST_PANE 或全屏认证墙）允许匹配底部 12 行控制区；
# - 当底栏已回到就绪态（? for shortcuts）时，仅接受行首带结构化错误/提示前缀
#   （如 ``Error:``、``401``、``Please run /login``、``Invalid api key``）的真实阻断行，
#   防止回复正文里的示例句（如 ``The tool returned unauthorized``）在上一轮收尾或
#   下一轮误触发 ``needs_input``。
_NEEDS_INPUT_TAIL_LINES = 12
_NEEDS_INPUT_PATTERN = re.compile(
    r"(?i:do\s+you\s+trust\s+the\s+contents\s+of\s+this\s+project"
    r"|invalid\s+api\s+key|api\s+key[^\n]{0,40}(?:invalid|expired)"
    r"|not\s+logged\s+in"
    r"|not\s+signed\s+in"
    r"|select\s+login\s+method\s*:"
    r"|(?:(?:http|api|status|error|code)[\s:(-]*401\b"
    r"|\b401\s+(?:unauthorized|unauthenticated)\b"
    r"|(?:api\s+error|error|fatal)(?:\s*\([^)]*\))?\s*[:：\-]\s*(?:unauthorized|unauthenticated)\b)"
    r"|authentication\s+failed"
    r"|insufficient\s+(?:credit|balance|quota)|quota\s+exceeded"
    r"|you\s+have\s+reached\s+your\s+(?:usage\s+)?limit"
    r"|please\s+(?:run\s*/?login|log\s*in|sign\s+in\s+to\s+continue))"
)
_NEEDS_INPUT_BLOCK_START_LINE = re.compile(
    r"^\s*(?:○\s+Thought\b|Thought\s+for\s+\d+|[●⏺]\s|⎿)"
)
_NEEDS_INPUT_BORDER_RESET_LINE = re.compile(r"^\s*[╭╮╯╰┌┐└┘├┤┬┴┼─━]+\s*$")
_NEEDS_INPUT_NON_DIALOG_LINE = re.compile(
    r"^\s*(?:○\s+Thought\b|Thought\s+for\s+\d+|[●⏺]\s|⎿|\||[├└│┌┐╯╰╭╮─━]|\d+\s*[│|→])"
)
_NEEDS_INPUT_STRUCTURED_LINE = re.compile(
    r"^\s*(?:"
    r"(?:error|api\s+error|authentication|warning|fatal)(?:\s*\([^)]*\))?\s*[:：\-]"
    r"|(?:http\s*)?(?:401|403|429)\b"
    r"|(?:do\s+you\s+trust\s+the\s+contents\s+of\s+this\s+project"
    r"|invalid\s+api\s+key|api\s+key\b|not\s+logged\s+in|not\s+signed\s+in|select\s+login\s+method\s*:|authentication\s+failed"
    r"|insufficient\s+(?:credit|balance|quota)|quota\s+exceeded"
    r"|you\s+have\s+reached\s+your\s+(?:usage\s+)?limit"
    r"|please\s+(?:run\s*/?login|log\s*in|sign\s+in\s+to\s+continue))"
    r")",
    re.IGNORECASE,
)


_FENCE_LINE_RE = re.compile(r"^\s*(?:```|~~~)")
_CJK_PROSE_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_cli_system_error_line(raw_line: str) -> bool:
    """判断单行是否为列 0（无缩进）的纯 CLI 系统/认证错误横幅行（不含中文散文解释）。"""
    if not raw_line or raw_line[0].isspace():
        return False
    if _CJK_PROSE_RE.search(raw_line):
        return False
    return bool(
        _NEEDS_INPUT_STRUCTURED_LINE.match(raw_line)
        and _NEEDS_INPUT_PATTERN.search(raw_line)
    )


def _filter_dialog_tail_lines(text: str, *, tail_lines: int = _NEEDS_INPUT_TAIL_LINES) -> list[str]:
    """整屏块感知过滤后再取底部窗口：跳过多行折行思考块、多段助手正文块与工具输出块（#150）。

    先在完整屏面上追踪块起止状态，避免底部切片裁掉 ``○ Thought`` / ``●`` / ``⏺`` / ``⎿``
    块头导致无符号续行逃逸；普通段落空行不再盲目重置 ``in_non_dialog_block``，防止多段助手
    回复从第 2 段起逃逸；同时保留对块外真实系统报错（如分隔线后的报错或回复结束后末尾独立
    无缩进 CLI 错误横幅）的准确识别。
    """
    if not text:
        return []

    raw_lines = text.splitlines()
    annotated_non_empty: list[tuple[str, bool]] = []
    in_non_dialog_block = False
    in_fence = False
    n = len(raw_lines)
    idx = 0

    def _is_control_or_border(ln: str) -> bool:
        return bool(
            _INPUT_BOX.match(ln)
            or _FOOTER_READY.matches(ln)
            or _ESC_CANCEL.search(ln)
            or _NEEDS_INPUT_BORDER_RESET_LINE.match(ln)
        )

    def _next_paragraph_breaks_out(start_idx: int) -> bool:
        """检查空行后的下一段落是否为末尾独立的纯 CLI 系统报错块。

        仅当同时满足以下条件时才允许从 ``in_non_dialog_block`` 跳出：
        1. 该段落所有行均为无缩进的纯 CLI 系统/认证错误横幅行；
        2. 该段落之后直至下一个控制/边框行或屏尾，不再出现普通散文段落。
        """
        j = start_idx
        while j < n and not raw_lines[j].strip():
            j += 1
        if j >= n:
            return False
        if _is_control_or_border(raw_lines[j]) or _FENCE_LINE_RE.match(raw_lines[j]):
            return False
        if _NEEDS_INPUT_BLOCK_START_LINE.match(raw_lines[j]):
            return False
        para_lines: list[str] = []
        while j < n and raw_lines[j].strip():
            cur = raw_lines[j]
            if _is_control_or_border(cur) or _FENCE_LINE_RE.match(cur):
                break
            para_lines.append(cur)
            j += 1
        if not para_lines or not all(_is_cli_system_error_line(ln) for ln in para_lines):
            return False
        k = j
        while k < n:
            cur = raw_lines[k]
            if not cur.strip():
                k += 1
                continue
            if _is_control_or_border(cur):
                break
            if not _is_cli_system_error_line(cur):
                return False
            k += 1
        return True

    while idx < n:
        raw_line = raw_lines[idx]
        if not raw_line.strip():
            if in_non_dialog_block and not in_fence and _next_paragraph_breaks_out(idx + 1):
                in_non_dialog_block = False
            idx += 1
            continue
        if _is_control_or_border(raw_line):
            in_non_dialog_block = False
            in_fence = False
            annotated_non_empty.append((raw_line, False))
            idx += 1
            continue
        if _FENCE_LINE_RE.match(raw_line):
            in_fence = not in_fence
            annotated_non_empty.append((raw_line, False))
            idx += 1
            continue
        if in_fence:
            annotated_non_empty.append((raw_line, False))
            idx += 1
            continue
        if _NEEDS_INPUT_BLOCK_START_LINE.match(raw_line):
            in_non_dialog_block = True
            annotated_non_empty.append((raw_line, False))
            idx += 1
            continue
        if _NEEDS_INPUT_NON_DIALOG_LINE.match(raw_line):
            annotated_non_empty.append((raw_line, False))
            idx += 1
            continue
        if in_non_dialog_block:
            annotated_non_empty.append((raw_line, False))
            idx += 1
            continue
        annotated_non_empty.append((raw_line, True))
        idx += 1

    if not annotated_non_empty:
        return []
    window = annotated_non_empty[-tail_lines:]
    return [ln for ln, is_candidate in window if is_candidate]


class _AgyNeedsInput:
    """受控人工阻塞信号：整屏块感知过滤 + 底部控制/弹窗窗口，阻断折行思考与正文误触发。"""

    name = "agy-needs-input"

    def matches(self, text: str) -> bool:
        if not text:
            return False
        if is_terminal_busy(text):
            return False
        candidate_lines = _filter_dialog_tail_lines(text, tail_lines=_NEEDS_INPUT_TAIL_LINES)
        if not candidate_lines:
            return False
        filtered = "\n".join(candidate_lines)
        matched = False
        matched_snippet = ""
        if not _READY.matches(text):
            if _NEEDS_INPUT_PATTERN.search(filtered):
                matched = True
                matched_snippet = filtered
        else:
            hit_lines = [
                ln
                for ln in candidate_lines
                if _NEEDS_INPUT_PATTERN.search(ln) and _NEEDS_INPUT_STRUCTURED_LINE.match(ln)
            ]
            if hit_lines:
                matched = True
                matched_snippet = "\n".join(hit_lines)
        if matched and matched_snippet:
            try:
                from frago.ranking.store import observe_runtime_quota_text

                observe_runtime_quota_text(
                    "agy",
                    matched_snippet,
                    model_group="default",
                    source="driver_pane",
                )
            except Exception:
                pass
        return matched


_NEEDS_INPUT = _AgyNeedsInput()

# 视觉装饰行：边框、横线、状态栏、按键提示。只在退回读屏取答案时用到。
_CHROME_LINE = re.compile(
    r"^\s*(?:[╭╮╯╰│─┌┐└┘├┤┬┴┼━┃]|>|Gemini\s|\?\s+for\s+shortcuts|esc\s+to\s+cancel)"
)

# 认领起算点：按会话记住"起会话前一刻"的毫秒时间戳。agy 的摘要行在首轮提交后才有，
# 锚在启动之前即可罩住它；MUST 保留最早那个而不是每轮刷新。
_CLAIM_ANCHORS: MutableMapping[TmuxAgentSession, int] = WeakKeyDictionary()

# 首轮提交时记录的提示词去空白尾段（供转录首条 USER_INPUT 精确因果认领）。
_CLAIM_PROMPT_TAILS: MutableMapping[TmuxAgentSession, str] = WeakKeyDictionary()
_TAIL_CHARS = 32

# 已完成驱动侧一次性认领收尾（记派活账、改 tmux 窗口名）的会话。
_FINALIZED_CLAIMS: MutableMapping[TmuxAgentSession, str] = WeakKeyDictionary()

# launch 那一刻记下的锚点，键是 frago 会话标识。launch 拿不到 session 对象（会话对象
# 还在构造中），故先落在这里，首次需要认领时再挪进 ``_CLAIM_ANCHORS``。
_LAUNCH_ANCHORS: dict[str, int] = {}

# Enter 之后确认"确已提交"的轮询次数与重发上限。判据是 transcript 文件变长——那是
# 提交落地的结构化证据。读屏判"输入框空了"在真实 TUI 上有竞态，claude 侧为此死锁过。
_SUBMIT_VERIFY_POLLS = 20
_ENTER_RETRIES = 2


# ── 探测可执行文件 ──────────────────────────────────────────────────
def _locate() -> str | None:
    """agy 装在哪（复用 ``compat.find_agy_cli`` 统一判据，先查 ``~/.local/bin/agy``）。"""
    return find_agy_cli()


# ── 目录信任 ────────────────────────────────────────────────────────
def _settings_path() -> Path:
    """agy 存日常配置的文件（``colorScheme``、``model`` 与信任名单都在这一份里）。"""
    return agy_store.get_app_data_dir() / "settings.json"


def _onboarding_path() -> Path:
    """agy 判断是否跳过首次双屏向导的真实状态文件（``cache/onboarding.json``）。"""
    return agy_store.get_app_data_dir() / "cache" / "onboarding.json"


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    """读 JSON 对象文件。不存在返回空表；损坏或非 dict 返回 None（严禁覆盖）。"""
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _load_settings(path: Path) -> dict[str, Any] | None:
    """读配置。文件不存在给空表；读不动给 None（调用方据此放弃写入）。"""
    return _load_json_dict(path)


def _ensure_onboarding_ready() -> list[str]:
    """按放行裁决 D1（方案 1A）幂等补齐 agy 首次引导标记，严格遵守四条治理红线。

    1. 仅在 ``settings.json`` 缺少有效 ``colorScheme`` 时补写 ``"dark"``；已有任何合法
       ``colorScheme`` / ``model`` / ``trustedWorkspaces`` 等键一个字节不动；
    2. 仅在 ``cache/onboarding.json`` 缺失或 ``onboardingComplete != True`` 时原子写入
       ``{"consumerOnboardingComplete": true, "enterpriseOnboardingComplete": false,
       "onboardingComplete": true}``（保留其它已有键，绝不写入任何遥测开启标记）；
    3. 已有合法终态时零字节写入（mtime 不变）；文件损坏或写失败绝不阻断启动。
    """
    applied: list[str] = []
    try:
        s_path = _settings_path()
        s_data = _load_settings(s_path)
        if s_data is not None:
            existing_scheme = s_data.get("colorScheme")
            if not (isinstance(existing_scheme, str) and existing_scheme.strip()):
                s_data["colorScheme"] = "dark"
                s_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = s_path.with_name(f"{s_path.name}.frago.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(s_data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(str(tmp), str(s_path))
                applied.append("seed_agy_color_scheme")
    except Exception:
        logger.warning("could not pre-seed agy colorScheme", exc_info=True)

    try:
        o_path = _onboarding_path()
        o_data = _load_json_dict(o_path)
        if o_data is not None and o_data.get("onboardingComplete") is not True:
            updated = dict(o_data)
            updated["consumerOnboardingComplete"] = True
            updated["enterpriseOnboardingComplete"] = bool(
                updated.get("enterpriseOnboardingComplete", False)
            )
            updated["onboardingComplete"] = True
            o_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = o_path.with_name(f"{o_path.name}.frago.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(o_path))
            applied.append("seed_agy_onboarding_complete")
    except Exception:
        logger.warning("could not pre-seed agy cache/onboarding.json", exc_info=True)

    return applied


def _workspace_trust_candidates(cwd: str) -> list[str]:
    """返回 ``cwd`` 需写入 ``trustedWorkspaces`` 的去重路径列表（真实路径 + 逻辑路径）。

    macOS 软链（如 ``/tmp -> /private/tmp``、``/var -> /private/var``）上 ``agy``
    可能按 ``realpath`` 比对，而 Linux 容器中经 ``tmux -c <软链路径>`` 启动时（如
    ``/Users/frago -> /home/agy``），``agy 1.6.x`` 按未解软链的逻辑 ``PWD`` 比对
    ``trustedWorkspaces``。当逻辑路径与真实路径不同时同时登记两者，即可彻底消除跨平台
    软链目录触发信任弹窗的错位问题；无软链差异时仅返回单一路径。
    """
    if not cwd:
        return []
    resolved = os.path.realpath(cwd)
    logical = os.path.normpath(os.path.abspath(cwd))
    if logical == resolved:
        return [resolved]
    return [resolved, logical]


def _prepare_config_seed(ctx: LaunchCtx) -> list[str]:
    """Tier B：启动前幂等补齐 agy 目录信任与首次引导标记（先读后判、零覆写、零遥测）。"""
    applied: list[str] = []
    try:
        candidates = _workspace_trust_candidates(ctx.cwd)
        s_data = _load_settings(_settings_path())
        before_trusted = (
            s_data.get("trustedWorkspaces")
            if isinstance(s_data, dict) and isinstance(s_data.get("trustedWorkspaces"), list)
            else []
        )
        already_trusted = bool(candidates) and all(c in before_trusted for c in candidates)
        _ensure_workspace_trusted(ctx.cwd)
        if not already_trusted and candidates:
            after = _load_settings(_settings_path())
            after_trusted = (
                after.get("trustedWorkspaces")
                if isinstance(after, dict) and isinstance(after.get("trustedWorkspaces"), list)
                else []
            )
            if all(c in after_trusted for c in candidates):
                applied.append("seed_agy_workspace_trust")
    except Exception:
        logger.warning("agy Tier B workspace trust seed failed", exc_info=True)
    applied.extend(_ensure_onboarding_ready())
    return applied


def _probe_readiness(ctx: LaunchCtx) -> dict[str, Any]:
    """100% 纯只读探测 agy 启动前置就绪状态（零磁盘写入、零网络请求）。"""
    located = _locate()
    installed = bool(located)

    candidates = _workspace_trust_candidates(ctx.cwd) if ctx.cwd else []
    s_data = _load_settings(_settings_path())
    trusted_list = (
        s_data.get("trustedWorkspaces")
        if isinstance(s_data, dict) and isinstance(s_data.get("trustedWorkspaces"), list)
        else []
    )
    ws_trusted = bool(candidates) and all(c in trusted_list for c in candidates)
    has_color = bool(
        isinstance(s_data, dict)
        and isinstance(s_data.get("colorScheme"), str)
        and s_data["colorScheme"].strip()
    )

    o_data = _load_json_dict(_onboarding_path())
    onboarding_done = bool(
        isinstance(o_data, dict) and o_data.get("onboardingComplete") is True and has_color
    )

    prerequisites: list[dict[str, Any]] = [
        {
            "kind": "binary_installed",
            "satisfied": installed,
            "tier": "fail_fast_human_required",
            "detail": "已检测到 agy CLI" if installed else "未检测到 agy CLI",
            **({} if installed else {"reason_code": "kernel_unavailable"}),
        },
        {
            "kind": "onboarding_completed",
            "satisfied": onboarding_done,
            "tier": "idempotent_config_seed",
            "detail": (
                "首次引导标记与主题已就绪"
                if onboarding_done
                else "缺少 cache/onboarding.json 或 colorScheme（启动前自动幂等补缺，零遥测）"
            ),
        },
        {
            "kind": "workspace_trusted",
            "satisfied": ws_trusted,
            "tier": "idempotent_config_seed",
            "detail": (
                "当前目录已在 trustedWorkspaces 名单内"
                if ws_trusted
                else "当前目录尚未预写信任（启动前自动幂等补缺）"
            ),
        },
        {
            "kind": "permission_mode_bypassed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "启动命令携带 --dangerously-skip-permissions",
        },
        {
            "kind": "update_modal_suppressed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "独立后台更新器不阻断交互输入框",
        },
    ]

    auto_actions: list[str] = []
    if not onboarding_done:
        auto_actions.append("seed_agy_onboarding")
    if not ws_trusted:
        auto_actions.append("seed_agy_workspace_trust")

    blocking_reasons: list[str] = []
    if not installed:
        status = "kernel_missing"
        blocking_reasons.append("kernel_unavailable")
    elif auto_actions:
        status = "needs_auto_prepare"
    else:
        status = "ready"

    return {
        "kernel": "agy",
        "display_name": "Antigravity CLI",
        "status": status,
        "installed": installed,
        "binary_path": located,
        "prerequisites": prerequisites,
        "blocking_reasons": blocking_reasons,
        "auto_prepare_actions": auto_actions,
        "telemetry_enabled": False,
    }


# Google OAuth access token 每小时到期；临期或过期冷启动时 agy TUI 会短暂闪出未登录菜单屏，
# 同时后台异步用 refresh_token 换新令牌（正常约 0.5s，弱网下可能达 1–3s）。为 agy-auth-wall
# 设置 5s 持续宽限窗：既放行后台刷新后自然切入就绪态，又保证真未登录在 5s+ 后立即收口清理。
AGY_AUTH_WALL_GRACE_S: float = 5.0

_AGY_STARTUP_READINESS_SPEC = StartupReadinessSpec(
    probe_readiness=_probe_readiness,
    prepare_env_and_flags=None,
    prepare_config_seed=_prepare_config_seed,
    pre_ready_modal_handlers=(),
    startup_blocker_rules=(
        StartupBlockerRule(
            name="agy-onboarding-wizard",
            reason_code="startup_onboarding_required",
            pattern=r"Choose\s+your\s+color\s+scheme|Terms\s+of\s+Service\s*&\s*Data\s+Use",
            streak_required=2,
            remediation_hint="在终端运行一次 agy 完成首次初始化引导后重试。",
        ),
        StartupBlockerRule(
            name="agy-workspace-trust",
            reason_code="startup_trust_required",
            pattern=r"Do\s+you\s+trust\s+the\s+contents\s+of\s+this\s+project",
            streak_required=2,
            remediation_hint="确认该工作目录信任权限后重试。",
        ),
        StartupBlockerRule(
            name="agy-session-missing",
            reason_code="startup_session_missing",
            pattern=r"conversation\s+\S+\s+not\s+found|No\s+conversation\s+found",
            streak_required=1,
            remediation_hint="原会话记录不存在，请新建会话继续。",
        ),
        StartupBlockerRule(
            name="agy-quota-billing",
            reason_code="startup_quota_or_billing_blocked",
            pattern=(
                r"quota\s+exceeded|insufficient\s+(?:credit|balance|quota)"
                r"|subscription[^\n]{0,24}(?:expired|invalid)|you\s+have\s+reached\s+your\s+(?:usage\s+)?limit"
            ),
            streak_required=2,
            remediation_hint="请检查账号额度或切换可用模型后重试。",
        ),
        StartupBlockerRule(
            name="agy-auth-wall",
            reason_code="startup_auth_required",
            pattern=(
                r"not\s+logged\s+in|not\s+signed\s+in|select\s+login\s+method\s*:"
                r"|authentication\s+failed|invalid\s+api\s+key"
                r"|api\s+key[^\n]{0,40}(?:invalid|expired)"
                r"|please\s+(?:run\s*/?login|log\s*in|sign\s+in)"
            ),
            streak_required=2,
            remediation_hint="请先完成 agy 登录或检查连接凭据后重试。",
            min_duration_s=AGY_AUTH_WALL_GRACE_S,
        ),
    ),
)


def _ensure_workspace_trusted(cwd: str) -> None:
    """起 TUI 前把 ``cwd`` 写进 agy 的信任名单，好让信任菜单不再出现。

    哪个环节出事、当事人看到什么：交互式 agy 对任何还没被信任过的工作目录都会先拦
    一道 ``Do you trust the contents of this project?`` 菜单。frago 用交互式 TUI
    驱动 agy，这道菜单必现，而就绪信号（状态栏 ``? for shortcuts``）永不匹配这一屏
    ——会话干等到 ``open()`` 超时、以 ``TmuxStartupError`` 收场。也就是"第一次在某个
    新目录跑 frago agent 就卡死"。

    用户主动在某目录跑 frago agent 本就等于信任它，故把这份信任幂等写进 agy 自己的
    登记，也就是他手点 "Yes, I trust this folder" 会落的同一个数组。

    三条约束，缺一不可：
    - **只增 ``trustedWorkspaces`` 的一个元素**。这份文件里还存着用户的
      ``colorScheme`` 与 ``model``，逐键原样保留，只回写这一个数组。
    - **值确实要变才写**。已在名单里就一个字节都不动，不与正在跑的 agy 抢盘。
    - **写失败绝不阻断启动**。最坏是菜单照常弹（与现状一致），而不是让一次配置写错
      把 agent 启动整个打死。走临时文件 + ``os.replace`` 原子替换收窄窗口。
    """
    try:
        # 软链目录同时登记 realpath 与逻辑 abspath，避免 macOS 与 Linux 容器下 agy 比对口径差异触发信任弹窗。
        candidates = _workspace_trust_candidates(cwd)
        if not candidates:
            return
        path = _settings_path()
        data = _load_settings(path)
        if data is None:
            logger.warning(
                "agy settings at %s is not a JSON object; leaving it alone", path
            )
            return
        trusted = data.get("trustedWorkspaces")
        if not isinstance(trusted, list):
            trusted = []
        missing = [c for c in candidates if c not in trusted]
        if not missing:
            return
        data["trustedWorkspaces"] = [*trusted, *missing]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(path))
        logger.debug("pre-trusted %s for agy", missing)
    except Exception:  # 信任写入尽力而为，NEVER 让它把 launch 打死
        logger.warning("could not pre-trust workspace %r for agy", cwd, exc_info=True)


# ── 启动 ────────────────────────────────────────────────────────────
def _bound_session_id(session: TmuxAgentSession) -> str | None:
    """该会话对应的 agy 原生会话编号；未认领时 None。"""
    if session.native_session_id:
        return session.session_id
    return agy_store.get_binding(session.session_id)


def _model_flag(ctx: LaunchCtx) -> str:
    """原生登录或显式覆盖时的 --model 启动参数；仅当 ctx.model 非空时注入。"""
    model = (ctx.model or "").strip()
    if not model:
        return ""
    return f" --model {shlex.quote(model)}"


def _launch(ctx: LaunchCtx) -> str:
    """启动命令。恢复已停会话前硬核验目标记录存在性，缺失即抛 409 session_record_missing 严禁静默裸起。

    - 携带 ``ctx.initial_prompt`` 时走第一梯队冷启动直传原型：
      ``agy --dangerously-skip-permissions [--model ...] --resume <ID> -i "<短指令>"``；
    - 不携带 ``initial_prompt``（预热/三段式 fallback）时沿用既有 ``--conversation <ID>``。
    """
    _ensure_workspace_trusted(ctx.cwd)
    _ensure_onboarding_ready()
    model_part = _model_flag(ctx)
    prompt_part = f" -i {shlex.quote(ctx.initial_prompt)}" if ctx.initial_prompt is not None else ""

    if ctx.native_session_id:
        if not agy_store.conversation_exists(ctx.session_id):
            raise TmuxSendError(
                ctx.session_id,
                "原会话记录已不存在或无法读取，请新建任务继续。",
                error_kind="session_record_missing",
            )
        if ctx.initial_prompt is not None:
            return f"agy {_BASE_FLAGS}{model_part} --resume {ctx.session_id}{prompt_part}"
        return f"agy {_BASE_FLAGS}{model_part} --conversation {ctx.session_id}"

    bound = agy_store.get_binding(ctx.session_id)
    if bound:
        if agy_store.conversation_exists(bound):
            if ctx.initial_prompt is not None:
                return f"agy {_BASE_FLAGS}{model_part} --resume {bound}{prompt_part}"
            return f"agy {_BASE_FLAGS}{model_part} --conversation {bound}"
        if ctx.require_existing_session:
            raise TmuxSendError(
                ctx.session_id,
                "原会话记录已不存在或无法读取，请新建任务继续。",
                error_kind="session_record_missing",
            )
        agy_store.drop_binding(ctx.session_id)
    elif ctx.require_existing_session:
        raise TmuxSendError(
            ctx.session_id,
            "原会话记录已不存在或无法读取，请新建任务继续。",
            error_kind="session_record_missing",
        )
    # 认领的起算点锚在新会话裸起之前：转录与摘要行都是会话建出来之后才写的，锚晚了会错过它。
    _LAUNCH_ANCHORS.setdefault(ctx.session_id, int(time.time() * 1000))
    return f"agy {_BASE_FLAGS}{model_part}{prompt_part}"


def _verify_resume_target_exists(ctx: LaunchCtx) -> bool:
    target_sid = ctx.session_id if ctx.native_session_id else agy_store.get_binding(ctx.session_id)
    if not target_sid:
        return False
    return bool(agy_store.conversation_exists(target_sid))


def _cold_start_baseline(session: TmuxAgentSession) -> int | None:
    sid = _bound_session_id(session)
    if not sid:
        return None
    path = agy_store.display_transcript_path(sid)
    try:
        return int(path.stat().st_size) if path.exists() else 0
    except OSError:
        return None


def _cold_start_advanced(
    _session: TmuxAgentSession, baseline: int | None, current: int | None
) -> bool:
    if baseline is None:
        return isinstance(current, int) and current > 0
    return isinstance(current, int) and current > baseline


AGY_COLD_START_CONFIRM_WINDOW_S: float = 15.0

_AGY_COLD_START_SPEC = ColdStartSpec(
    confirm_window_s=AGY_COLD_START_CONFIRM_WINDOW_S,
    supports_resume_delivery=True,
    supports_new_session_delivery=False,
    verify_resume_target_exists=_verify_resume_target_exists,
    transcript_baseline=_cold_start_baseline,
    has_transcript_advanced=_cold_start_advanced,
    missing_session_patterns=(
        r'warning:\s*conversation\s+"[^"]+"\s+not\s+found',
        r"conversation\s+\S+\s+not\s+found",
    ),
    unsupported_flag_patterns=(r"flags provided but not defined:",),
    startup_block_patterns=(
        r"do\s+you\s+trust\s+the\s+contents\s+of\s+this\s+project",
        r"invalid\s+api\s+key",
        r"api\s+key[^\n]{0,40}(?:invalid|expired)",
        r"not\s+logged\s+in",
        r"not\s+signed\s+in",
        r"select\s+login\s+method\s*:",
        r"authentication\s+failed",
        r"please\s+(?:run\s*/?login|log\s*in|sign\s+in\s+to\s+continue)",
    ),
)


# ── 认领 ────────────────────────────────────────────────────────────
def _claim_anchor(session: TmuxAgentSession) -> int | None:
    """认领的起算点（毫秒）。三处依次退让，都取不到时 None。

    **不能只信进程内那两处。** ``frago agent start`` 与之后的每一次
    ``frago agent send`` 是各自独立的进程，``_LAUNCH_ANCHORS`` / ``_CLAIM_ANCHORS``
    活不过第一条命令。codex 那边不显这个问题，是因为它的 rollout 文件在会话建出来
    的那一刻就存在，认领在**启动那一趟**就做完了；agy 的会话编号要等第一轮提交之后
    才进摘要库，认领因此正好发生在启动进程早已退出的那一刻——只信进程内的话，它会
    永远认不到，完成探针永远 None，然后静默退回读屏（2026-10-14 实机就是这么错的：
    五轮全答对了，回文本却全空）。

    所以补了第三处：问 tmux 这场会话什么时候建的。那个时刻跨进程都在，且一定早于
    会话编号出现的那一刻。
    """
    memo = _CLAIM_ANCHORS.get(session)
    if memo is not None:
        return memo
    launched = _LAUNCH_ANCHORS.get(session.session_id)
    if launched is not None:
        _CLAIM_ANCHORS[session] = launched
        return launched
    created = session.created_at()
    if created is None:
        return None
    anchor = int(created * 1000)
    _CLAIM_ANCHORS[session] = anchor
    return anchor


# 每拍最多尝试一次 _claim_once（避免同拍 _ok 与 transcript_path_for 重复扫盘/查库）
_CLAIM_TICK_MISS: MutableMapping[TmuxAgentSession, int] = WeakKeyDictionary()


def _claim_once(session: TmuxAgentSession) -> str | None:
    """认领动作：一次廉价尝试（单次读盘/读库，不轮询、不阻塞）。

    这是**副作用**，不是判定——认不到只说明 agy 还没写下转录或摘要，与本轮提交
    有没有落地毫不相干。已有身份时直接返回 None，映射一旦建立就不再重认，重认会让
    两场会话的记录互串。全程吞异常：库被占、映射文件不可写都只是"这次没认到"。
    """
    poll_seq = 0
    seq_fn = getattr(session, "current_poll_seq", None)
    if callable(seq_fn):
        with contextlib.suppress(Exception):
            poll_seq = int(seq_fn() or 0)
    if poll_seq > 0:
        with contextlib.suppress(TypeError):
            if _CLAIM_TICK_MISS.get(session) == poll_seq:
                return None

    claimed: str | None = None
    try:
        if session.native_session_id:
            return None
        if session in _FINALIZED_CLAIMS:
            return None
        exclude_ids: set[str] = set()
        with contextlib.suppress(Exception):
            from frago.session.session_origin import find_relation, parent_from_env

            env_parent = parent_from_env()
            if env_parent:
                exclude_ids.add(env_parent)
            pre_rel = find_relation(session.session_id)
            if pre_rel is not None and pre_rel.get("parent"):
                exclude_ids.add(str(pre_rel["parent"]))
        is_human_webui_handle = (
            str(getattr(session, "session_id", "") or "").startswith("webui-")
            or getattr(session, "origin", None) == "human"
        )
        if not is_human_webui_handle:
            with contextlib.suppress(Exception):
                from frago.session.async_dispatch import list_dispatch_jobs

                for job in list_dispatch_jobs(
                    target_session_id=session.session_id,
                    active_only=True,
                    _reconcile=False,
                ):
                    if job.caller_session_id:
                        exclude_ids.add(job.caller_session_id)

        existing = agy_store.get_binding(session.session_id)
        if existing is not None and existing in exclude_ids:
            logger.warning(
                "Dropping self-referential agy binding %s -> %s (matches caller)",
                session.session_id,
                existing,
            )
            agy_store.drop_binding(session.session_id)
            existing = None
        if existing is not None:
            # 若本会话以未绑定状态裸起（锚点在），说明 agy-hook 已在 SessionStart 抢先写好了
            # 绑定；此处仍需完成一次驱动侧收尾（记派活账、改 tmux 窗口名）。
            if session not in _CLAIM_ANCHORS and session.session_id not in _LAUNCH_ANCHORS:
                _FINALIZED_CLAIMS[session] = existing
                return None
            claimed = existing
        else:
            since_ms = _claim_anchor(session)
            if since_ms is None:
                if poll_seq > 0:
                    with contextlib.suppress(TypeError):
                        _CLAIM_TICK_MISS[session] = poll_seq
                return None
            claimed = agy_store.claim_and_bind(
                session.session_id,
                session.cwd,
                since_ms,
                prompt_tail=_CLAIM_PROMPT_TAILS.get(session),
                exclude_ids=exclude_ids or None,
            )
            if not claimed:
                if poll_seq > 0:
                    with contextlib.suppress(TypeError):
                        _CLAIM_TICK_MISS[session] = poll_seq
                return None
        with contextlib.suppress(TypeError):
            _CLAIM_TICK_MISS.pop(session, None)
        _FINALIZED_CLAIMS[session] = claimed
        # 认到真编号，顺手把「这场是 frago 派出去的」记进会话关系账——父会话编号从起会话
        # 那一刻的环境里认。记账 MUST 在这里做：绑定表在会话收场时就清了，跑完之后再想拿
        # 这个编号已经拿不到。
        #
        # **认不出派活者就不记**（见 ``record_attributed_dispatch``）：走到这一步的有两种
        # 情形——主会话派活，和人在网页上自己新建会话。后者没有派它的那场会话，不该被记成
        # worker。驱动里这两条路长得一模一样，只认得出父亲这一条判据。
        from frago.session.session_origin import record_attributed_dispatch

        record_attributed_dispatch(
            claimed,
            agent_type="agy",
            cwd=session.cwd,
            handle=session.session_id,
            origin=getattr(session, "origin", None),
        )
        with contextlib.suppress(Exception):
            from frago.session.async_dispatch import sync_claimed_target_session_id

            sync_claimed_target_session_id(
                session.session_id,
                claimed,
                agent_type="agy",
                cwd=session.cwd,
            )
        # 认到真编号就把这个窗口改认它。名字与真编号一致之后，常驻池重启时按名字就能
        # 找到这个还活着的窗口并接管，不必另起一个去续接同一场对话。改不动只是名字
        # 留在原处，不阻断认领本身。
        if not session.rename_tmux(claimed):
            logger.debug(
                "agy claimed %s for %s but could not rename %s",
                claimed,
                session.session_id,
                session.tmux_name,
            )
    except Exception:
        logger.debug("agy claim attempt raised", exc_info=True)
        return None
    _LAUNCH_ANCHORS.pop(session.session_id, None)
    _CLAIM_PROMPT_TAILS.pop(session, None)
    logger.debug("agy claimed session %s for %s", claimed, session.session_id)
    return claimed


def transcript_path_for(session: TmuxAgentSession) -> Path | None:
    """该会话的原文文件路径（流式读取与投喂验证共用，优先未截断的 ``transcript_full.jsonl``）。未认领时 None。"""
    sid = _claim_once(session) or _bound_session_id(session)
    if sid is None:
        return None
    path = agy_store.display_transcript_path(sid)
    return path if path.exists() else None


# ── 提交（短载体落盘能力已抽象至 frago.agent_driver.prompt_carrier，保留模块别名兼容既有测试） ──
def _agy_prompt_spool_dir() -> Path:
    return _common_prompt_spool_dir("agy")


def _spool_agy_prompt_file(content: str, *, prefix: str, session_id: str) -> Path | None:
    return _common_spool_prompt_file(
        content, agent_type="agy", prefix=prefix, session_id=session_id
    )


def _transcript_size(session: TmuxAgentSession) -> int | None:
    path = transcript_path_for(session)
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


def _has_idle_input_box(tail: str) -> bool:
    """判断底部控制区是否存在空闲输入提示符（裸 ``>`` 或就绪态 Auto 模式占位框）。"""
    if not tail:
        return False
    if _INPUT_BOX.search(tail) is not None:
        return True
    return bool(_AUTO_MODE_INPUT_BOX.search(tail) and _FOOTER_READY.matches(tail))


def _has_autocomplete_popup(pane: str) -> bool:
    """判断 agy 空闲终端是否残留命令/文件自动补全浮层（如 ``No matches`` + 导航栏 + ``esc to cancel``）。"""
    tail = _control_tail(pane)
    if not tail:
        return False
    if _has_live_spinner(pane):
        return False
    return bool(_AUTOCOMPLETE_POPUP_RE.search(tail) and _ESC_CANCEL.search(tail))


def _has_optional_survey(pane: str) -> bool:
    """Only recognize the exact, dismissible survey in the idle controls, not quoted text."""
    tail = _control_tail(pane)
    return bool(
        tail
        and _FOOTER_READY.matches(tail)
        and not _has_idle_input_box(tail)
        and not _has_live_spinner(pane)
        and not is_agent_view_split(pane)
        and _OPTIONAL_SURVEY_RE.search(tail)
    )


def _dismiss_optional_survey(
    session: TmuxAgentSession, *, had_baseline: bool = False
) -> str | None:
    """Skip once, and require a fresh, idle input box before any prompt is sent."""
    pane = _capture_pane_safe(session)
    if is_view_drifted(pane, had_baseline=had_baseline) or _has_live_spinner(pane):
        return None
    if _has_optional_survey(pane):
        # A model can quote the exact survey. Only send Skip when its
        # lines are outside assistant/tool output blocks.
        dialog = "\n".join(_filter_dialog_tail_lines(pane))
        if not _OPTIONAL_SURVEY_RE.search(dialog):
            return None
        session.send_keys("0")
        for _ in range(_SURVEY_DISMISS_POLLS):
            session._sleep(_POPUP_DISMISS_SETTLE_DELAY_S)
            pane = _capture_pane_safe(session)
            if is_view_drifted(pane, had_baseline=had_baseline) or _has_live_spinner(pane):
                return None
            if _READY.matches(pane) and _has_idle_input_box(_control_tail(pane)):
                return pane
        return None
    if (
        not is_view_drifted(pane, had_baseline=had_baseline)
        and _READY.matches(pane)
        and _has_idle_input_box(_control_tail(pane))
    ):
        return pane
    return None


_BG_FOOTER_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BG_FOOTER_TASKS_RE = re.compile(r"\b[1-9]\d*\s+tasks?\s*[·•]\s*/tasks\b", re.IGNORECASE)
_BG_FOOTER_RUNNING_RE = re.compile(
    r"[●•]\s*\[\d{2}:\d{2}:\d{2}\][^\n]*\brunning\b", re.IGNORECASE
)


def has_active_bg_footer(pane: str) -> bool:
    """独立纯函数：仅扫描 agy 终端最后 8 行非空文本，识别活跃后台任务底栏指示器。

    识别模式：
    - ``N task(s) · /tasks``（如 ``2 tasks · /tasks``）
    - ``● [HH:MM:SS] ... running``

    **硬红线（Top-5 Defense 3）**：本函数严禁并入 :func:`is_terminal_busy`，
    避免常驻后台任务/cron 反向阻断前台人类输入与 ``send``；仅由
    ``AgySessionAdapter.probe_turn_completion`` 用作 ``stale_bg_abandoned_complete`` 护栏。
    """
    if not pane:
        return False
    plain = _BG_FOOTER_ANSI_RE.sub("", pane)
    non_empty = [line for line in plain.splitlines() if line.strip()]
    if not non_empty:
        return False
    footer_tail = "\n".join(non_empty[-8:])
    return bool(
        _BG_FOOTER_TASKS_RE.search(footer_tail)
        or _BG_FOOTER_RUNNING_RE.search(footer_tail)
    )


def is_terminal_busy(pane: str) -> bool:
    """agy 专属终端忙碌探针契约：区分「真有前台生成」与「空闲补全浮层 / 常驻后台 cron」。

    1. 空间收敛：底部控制区与 20 行转轮窗口隔离上方历史正文与 ``○ Thought`` 摘要；
    2. 实时转轮必为真忙态（含 ``Generating...`` 与 agy 1.6.x 盲文转轮 ``Working...`` / ``Running command...``）；
    3. 空闲终端残留自动补全浮层（``↑/↓ Navigate · enter Select · tab Complete`` + ``esc to cancel`` 且无转轮）
       不误判为前台生成忙态；
    4. 若仅出现 ``esc to cancel``（如挂有常驻后台 cron 时底栏常驻提示），但同时存在可交互空输入框
       且无实时生成转轮，则不再误判为不可输入（闭合 99fd9205 / 2f4cf789 现场 P0）。
    """
    tail = _control_tail(pane)
    if not tail:
        return False
    if _has_live_spinner(pane):
        return True
    if _has_autocomplete_popup(pane):
        return False
    return bool(_ESC_CANCEL.search(tail) and not _has_idle_input_box(tail))


def _pane_looks_busy(pane: str) -> bool:
    """判断当前 agy 终端窗格是否正处于忙碌生成态。"""
    return is_terminal_busy(pane)


# transcript 判完但 agy 窗格可能仍在重绘/收尾（典型 ~6s），有界短稳态等待参数。
AGY_IDLE_SETTLE_POLL_S = 0.2
AGY_IDLE_SETTLE_MAX_S = 8.0


def wait_until_pane_not_busy(
    session: Any,
    *,
    poll_s: float = AGY_IDLE_SETTLE_POLL_S,
    max_wait_s: float = AGY_IDLE_SETTLE_MAX_S,
    clock: Any = None,
    sleep_fn: Any = None,
) -> bool:
    """对转录已落盘但窗格仍呈忙态的 agy 会话执行有界短稳态等待（默认 0.2s 步长、上限 8s）。

    返回 True 表示窗格已脱离忙态；False 表示达到上限仍忙碌。
    """
    capture = getattr(session, "capture_pane", None)
    if not callable(capture):
        return True
    now_fn = clock or time.monotonic
    do_sleep = sleep_fn or getattr(session, "_sleep", None) or time.sleep
    deadline = now_fn() + max(0.0, float(max_wait_s))
    step = max(0.01, float(poll_s))
    while True:
        pane = _capture_pane_safe(session)
        if not is_terminal_busy(pane):
            return True
        remaining = deadline - now_fn()
        if remaining <= 0:
            return False
        do_sleep(min(step, remaining))


# 文本进框到按第一次 Enter 之间的短静置窗口，降低粘贴突发期间 Enter 被吞的概率。
_PASTE_SETTLE_S = 0.25
# 清残留探针：C-u 清缓冲区后敲入探针字符强制重绘，确认输入框仅剩 ``> x`` 后退格删除。
_CLEAR_PROBE_CHAR = "x"
_CLEAR_PROBE_ONLY = re.compile(rf"(?m)^\s*>\s+{_CLEAR_PROBE_CHAR}\s*$")
_CLEAR_RETRIES = 3
_CLEAR_PROBE_POLLS = 6


def _clear_input(session: TmuxAgentSession) -> bool:
    """清空 agy 输入框残留并经探针字符重绘确认缓冲区已空。"""
    for _ in range(_CLEAR_RETRIES):
        pane_before = _capture_pane_safe(session)
        if _has_optional_survey(pane_before):
            return _dismiss_optional_survey(
                session, had_baseline=bool(getattr(session, "native_session_id", False))
            ) is not None
        if pane_before and _AUTOCOMPLETE_POPUP_RE.search(_control_tail(pane_before, lines=10)):
            with contextlib.suppress(Exception):
                session.send_keys("Escape")
            session._sleep(_POPUP_DISMISS_SETTLE_DELAY_S)
        session.send_keys("C-u")
        session.send_text(_CLEAR_PROBE_CHAR)
        for _ in range(_CLEAR_PROBE_POLLS):
            pane_now = _capture_pane_safe(session)
            if pane_now and _CLEAR_PROBE_ONLY.search(_control_tail(pane_now, lines=8)):
                session.send_keys("BSpace")
                return True
            session._sleep(session._poll_interval_s)
        session.send_keys("BSpace")
        pane_after = _capture_pane_safe(session)
        tail_after = _control_tail(pane_after, lines=6)
        if tail_after and (
            _INPUT_BOX.search(tail_after) or _AUTO_MODE_INPUT_BOX.search(tail_after)
        ):
            return True
    return False


def _clear_input_best_effort(session: TmuxAgentSession) -> None:
    """投喂失败后的尽力清框：优先走带重绘确认的 ``_clear_input``，失败时退回 ``C-u``。"""
    try:
        if _clear_input(session):
            return
    except Exception:  # noqa: BLE001
        pass
    with contextlib.suppress(Exception):
        session.send_keys("C-u")


def _submit(session: TmuxAgentSession, prompt: str) -> None:
    """投喂一轮：文本进框 → Enter → 确认落地（确认不了才补发）。

    严格遵守 ``LifecycleActionFacet.submit: Callable[[TmuxAgentSession, str], None]`` 契约签名。
    落地判据是 **transcript 文件变长**。agy 一收到提交就把用户那一轮追加进记录，
    这是本地、即时、与提示词长度无关的证据。读屏判"输入框空了"在重绘中途会看见假象，
    补发的空 Enter 会落进下一轮——opencode 与 claude 两侧都为此付过代价。

    若窗格处于真忙态（前台生成中），立即抛出 ``TmuxSendError`` 快速失败，绝不静默
    ``return None`` 令上层进入 180 秒空等假死。
    """
    pane_now = ""
    capture = getattr(session, "capture_pane", None)
    if callable(capture):
        with contextlib.suppress(Exception):
            pane_now = capture() or ""
    if is_agent_view_split(pane_now):
        sid = str(getattr(session, "session_id", None) or "")
        logger.warning(
            "agy pane drifted into Agent View split screen; refusing to type any keystrokes (session=%s)",
            sid,
        )
        raise TmuxSendError(
            sid,
            f"agy 会话终端已切入代理分栏视图（Agent View），已拦截投喂以防误新建会话（session={sid}）",
            tmux_name=str(getattr(session, "tmux_name", "") or ""),
            tail=pane_now[-400:],
            error_kind="view_drifted",
        )
    if _has_autocomplete_popup(pane_now):
        sid = str(getattr(session, "session_id", None) or "")
        logger.warning(
            "agy pane has stale autocomplete popup on idle prompt; sending Escape to dismiss before submit (session=%s)",
            sid,
        )
        send_keys_fn = getattr(session, "send_keys", None)
        if callable(send_keys_fn):
            with contextlib.suppress(Exception):
                send_keys_fn("Escape")
            sleep_fn = getattr(session, "_sleep", None)
            if callable(sleep_fn) and _POPUP_DISMISS_SETTLE_DELAY_S > 0:
                sleep_fn(_POPUP_DISMISS_SETTLE_DELAY_S)
            if callable(capture):
                with contextlib.suppress(Exception):
                    refreshed = capture() or ""
                    if refreshed:
                        pane_now = refreshed
            if is_agent_view_split(pane_now):
                raise TmuxSendError(
                    sid,
                    f"agy 会话终端已切入代理分栏视图（Agent View），已拦截投喂以防误新建会话（session={sid}）",
                    tmux_name=str(getattr(session, "tmux_name", "") or ""),
                    tail=pane_now[-400:],
                    error_kind="view_drifted",
                )
    if _pane_looks_busy(pane_now):
        sid = str(getattr(session, "session_id", None) or "")
        logger.warning(
            "agy pane is busy (Generating / esc to cancel without idle prompt); refusing to type into input box (session=%s)",
            sid,
        )
        raise TmuxSendError(
            sid,
            f"agy 会话终端正在执行前台生成，暂不可输入（session={sid}）",
            tmux_name=str(getattr(session, "tmux_name", "") or ""),
            tail=pane_now[-400:],
            error_kind="busy",
        )

    _claim_once(session)
    baseline = _transcript_size(session)
    had_baseline = baseline is not None and baseline > 0
    if not had_baseline and not getattr(session, "native_session_id", False):
        # 纯冷启动防抢跑稳态复核：仅对刚经 open() 拉起且尚未投递首句的会话执行一次极短稳态复核，
        # 拦住 agy 初始化窗口内抢跑漂移进 Agent View 的场景，同时严禁拦截 ◆ New conversation。
        is_fresh_fn = getattr(session, "is_cold_start_pending_first_turn", None)
        sleep_fn = getattr(session, "_sleep", None)
        if callable(capture) and callable(is_fresh_fn) and bool(is_fresh_fn()):
            if callable(sleep_fn) and _COLD_START_SETTLE_DELAY_S > 0:
                sleep_fn(_COLD_START_SETTLE_DELAY_S)
            recheck_cold = ""
            with contextlib.suppress(Exception):
                recheck_cold = capture() or ""
            if recheck_cold:
                pane_now = recheck_cold
            if is_agent_view_split(pane_now):
                sid = str(getattr(session, "session_id", None) or "")
                logger.warning(
                    "agy cold-start pane drifted into Agent View during settle check; refusing to type (session=%s)",
                    sid,
                )
                raise TmuxSendError(
                    sid,
                    f"agy 会话终端已切入代理分栏视图（Agent View），已拦截投喂以防误新建会话（session={sid}）",
                    tmux_name=str(getattr(session, "tmux_name", "") or ""),
                    tail=pane_now[-400:],
                    error_kind="view_drifted",
                )
            if _pane_looks_busy(pane_now):
                sid = str(getattr(session, "session_id", None) or "")
                raise TmuxSendError(
                    sid,
                    f"agy 会话终端正在初始化或执行前台生成，暂不可输入（session={sid}）",
                    tmux_name=str(getattr(session, "tmux_name", "") or ""),
                    tail=pane_now[-400:],
                    error_kind="busy",
                )
    if had_baseline and is_view_drifted(pane_now, had_baseline=True):
        # 已有历史记录的老对话若顶部出现 ◆ New conversation，先短暂复核排除冷启动加载瞬态；
        # 若仍停留在新建对话屏，0 击键即刻拦截，杜绝向非目标会话投喂。
        sleep_fn = getattr(session, "_sleep", None)
        still_drifted = True
        if callable(capture) and not is_agent_view_split(pane_now):
            for _ in range(_VIEW_DRIFT_SETTLE_POLLS):
                if callable(sleep_fn):
                    sleep_fn(_VIEW_DRIFT_SETTLE_INTERVAL_S)
                recheck = ""
                with contextlib.suppress(Exception):
                    recheck = capture() or ""
                if recheck:
                    pane_now = recheck
                if not is_view_drifted(pane_now, had_baseline=True):
                    still_drifted = False
                    break
        if still_drifted:
            sid = str(getattr(session, "session_id", None) or "")
            logger.warning(
                "agy existing session pane drifted onto New conversation screen (baseline=%s); refusing to type (session=%s)",
                baseline,
                sid,
            )
            raise TmuxSendError(
                sid,
                f"agy 会话终端已偏离原对话视图（停留在新建对话屏），已拦截投喂以防误新建会话（session={sid}）",
                tmux_name=str(getattr(session, "tmux_name", "") or ""),
                tail=pane_now[-400:],
                error_kind="view_drifted",
            )
    # The ready footer also appears on this dismissible modal. Verify the
    # actual input after skipping rather than sending prompt text into it.
    if _has_optional_survey(pane_now):
        refreshed = _dismiss_optional_survey(session, had_baseline=had_baseline)
        if refreshed is None:
            sid = str(getattr(session, "session_id", None) or "")
            raise TmuxSendError(
                sid,
                "agy optional survey did not return to a verified idle input box; prompt not sent",
                tmux_name=str(getattr(session, "tmux_name", "") or ""),
                tail=_capture_pane_safe(session)[-400:],
                error_kind="other",
            )
        pane_now = refreshed
    prepared = _prepare_agy_prompt(prompt, session_id=session.session_id)
    squeezed_tail = "".join(prepared.split())[-_TAIL_CHARS:]
    if squeezed_tail:
        with contextlib.suppress(TypeError):
            _CLAIM_PROMPT_TAILS[session] = squeezed_tail
    session.send_text(prepared)
    if prepared:
        session._sleep(_PASTE_SETTLE_S)

    landed = False
    observed_busy = False
    enters_sent = 0
    for attempt in range(1 + _ENTER_RETRIES):
        if attempt > 0:
            recheck_pane = _capture_pane_safe(session)
            if is_agent_view_split(recheck_pane):
                sid = str(getattr(session, "session_id", None) or "")
                logger.warning(
                    "agy pane drifted into Agent View before enter retry #%d; aborting submit (session=%s)",
                    attempt + 1,
                    sid,
                )
                raise TmuxSendError(
                    sid,
                    f"agy 会话终端已切入代理分栏视图（Agent View），已中止补发回车（session={sid}）",
                    tmux_name=str(getattr(session, "tmux_name", "") or ""),
                    attempts=enters_sent,
                    tail=recheck_pane[-400:],
                    error_kind="view_drifted",
                )
            if _has_live_agent_safe(session) is False:
                sid = str(getattr(session, "session_id", None) or "")
                raise TmuxSendError(
                    sid,
                    f"agy 进程在首句投喂期间已意外退出（session={sid}）",
                    tmux_name=str(getattr(session, "tmux_name", "") or ""),
                    attempts=enters_sent,
                    tail=recheck_pane[-400:],
                    error_kind="other",
                )
            if not had_baseline and _pane_looks_busy(recheck_pane):
                # 窗格已明确进入前台生成态（Generating / esc to cancel），避免重复回车导致双发
                observed_busy = True
                break
        session.send_keys("Enter")
        enters_sent += 1
        for _ in range(_SUBMIT_VERIFY_POLLS):
            if baseline is None:
                # 首轮送出前 agy 尚未建库落盘，baseline 为 None；Enter 后一旦认到且
                # transcript 已有字节写入（> 0），说明首轮提交已落地，切勿 break 后重发 Enter。
                size = _transcript_size(session)
                if size is not None:
                    if size > 0:
                        landed = True
                        break
                    baseline = 0
            else:
                size = _transcript_size(session)
                if size is not None and size > baseline:
                    landed = True
                    break
            session._sleep(session._poll_interval_s)
        if landed:
            break
        logger.debug(
            "agy submit unconfirmed after enter #%d; resending (session=%s)",
            attempt + 1,
            session.session_id,
        )
        if attempt < _ENTER_RETRIES:
            session._sleep(min(0.5 * (2**attempt), 2.0))
    if not landed:
        attempts = enters_sent or (1 + _ENTER_RETRIES)
        final_pane = _capture_pane_safe(session)
        tail = final_pane[-400:]
        sid = str(getattr(session, "session_id", None) or "")
        if is_agent_view_split(final_pane):
            logger.warning(
                "agy submit unconfirmed and pane is in Agent View split after %d enters (session=%s)",
                attempts,
                sid,
            )
            raise TmuxSendError(
                sid,
                f"agy 会话终端已切入代理分栏视图（Agent View），首句未能落地（session={sid}）",
                tmux_name=str(getattr(session, "tmux_name", "") or ""),
                attempts=attempts,
                tail=tail,
                error_kind="view_drifted",
            )
        if _has_live_agent_safe(session) is False:
            raise TmuxSendError(
                sid,
                f"agy 进程在投喂期间已意外退出（session={sid}）",
                tmux_name=str(getattr(session, "tmux_name", "") or ""),
                attempts=attempts,
                tail=tail,
                error_kind="other",
            )
        if had_baseline:
            _clear_input_best_effort(session)
            logger.warning(
                "agy submit unconfirmed after %d enters with baseline=%s (session=%s)",
                attempts,
                baseline,
                sid,
            )
            raise TmuxSendError(
                sid,
                f"agy 消息投喂未落地：已尝试 {attempts} 次回车，会话记录仍未增长（baseline={baseline}），已清理输入框",
                tmux_name=str(getattr(session, "tmux_name", "") or ""),
                attempts=attempts,
                tail=tail,
                error_kind="submit_unconfirmed",
            )
        # 冷启动首轮（had_baseline=False）：仅在确凿看到终端进入前台生成忙态时才允许进入完成轮询
        # （且上层新会话服务仍有独立有界认领超时兜底）；若窗格未切忙且转录零落地，绝不静默滑入无限轮询。
        if observed_busy or _pane_looks_busy(final_pane):
            logger.debug(
                "agy cold-start pane entered active busy state before transcript claim; "
                "proceeding to completion polling (session=%s)",
                sid,
            )
            return
        _clear_input_best_effort(session)
        logger.warning(
            "agy cold-start submit unconfirmed after %d enters with zero transcript progress (session=%s)",
            attempts,
            sid,
        )
        raise TmuxSendError(
            sid,
            f"agy 冷启动首句投喂未落地：已尝试 {attempts} 次回车，未检测到会话建立或生成进展，已清理输入框",
            tmux_name=str(getattr(session, "tmux_name", "") or ""),
            attempts=attempts,
            tail=tail,
            error_kind="submit_unconfirmed",
        )


# ── 完成探针 ────────────────────────────────────────────────────────
_EMPTY_ANSWER_NOTE = "agy 本轮结束但未产出有效文本输出，可能是上游异常或空答中断。"
_TURN_CANCELED_NOTE = agy_store.TURN_CANCELED_MESSAGE
_STARTUP_EMPTY_EXIT_NOTE = (
    "agy 启动期/早期无声退出且未产出任何有效文本回复（可能登录态失效、模型不可用或进程异常退出）。"
)
_MID_TURN_EXIT_NOTE = (
    "agy 本轮执行中途退出，可能已执行工具或产生副作用，请检查会话记录后再决定是否重新派发。"
)
_STARTUP_NEEDS_INPUT_NOTE = "agy 在进入就绪前等待人工确认或认证输入。"
_PENDING_BG_IDLE_TIMEOUT_NOTE = (
    "agy 后台任务挂账未销账且终端长期处于空闲就绪态、转录无进展，已触发安全兜底收口。"
)
_FATAL_NETWORK_ERROR_RE = re.compile(
    r"(?i:"
    r"connection\s+(?:refused|reset|closed|timed\s*out|lost|aborted|error)"
    r"|network\s+(?:error|unreachable|is\s+down|disconnected)"
    r"|network\s+issue\s+connecting\s+to\s+the\s+server"
    r"|no\s+internet(?:\s+connection)?"
    r"|dial\s+tcp\b"
    r"|no\s+such\s+host"
    r"|dns\s+(?:error|lookup|resolution)"
    r"|tls\s+handshake(?:\s+timeout|\s+failed)?"
    r"|\b(?:econnrefused|econnreset|enotfound|enetunreach|etimedout|ehostunreach)\b"
    r"|socket\s+hang\s+up"
    r"|fetch\s+failed"
    r"|the\s+stream\s+was\s+interrupted"
    r"|unexpected\s+eof"
    r'|(?:post|get|put|patch|delete|head|options)\s+"[^"\n]+":\s*eof\b'
    r"|\bcontext\s+deadline\s+exceeded\b"
    r"|\bstream\s+idle\s+timeout\b"
    r"|failed\s+to\s+connect"
    r"|unable\s+to\s+(?:connect|reach)"
    r"|\b(?:unavailable|unauthenticated|deadline_exceeded)\b"
    r")"
)
_ELIGIBILITY_FATAL_RE = re.compile(
    r"(?i:eligibility\s+check(?:\s+failed)?|failed\s+eligibility\s+check)"
)
_RETRYING_HINT_RE = re.compile(
    r"(?i:\bretrying\b|\bretry\s+in\s+\d|attempt\s+\d+\s*/\s*\d+\s*\.{2,3})"
)
_FATAL_BANNER_LINE_PREFIX_RE = re.compile(
    r"^\s*(?:[⚠✕✗⎿]|(?:error|api\s+error|fatal|connection\s+error|network\s+error)\s*[:：\-]?)",
    re.IGNORECASE,
)


def _has_live_spinner(pane: str) -> bool:
    """判断底部控制区及近期转轮窗口是否正处于活跃生成/执行转轮态。"""
    if not pane:
        return False
    tail = _control_tail(pane)
    if tail and _LIVE_SPINNER.search(tail):
        return True
    spinner_window = _control_tail(pane, lines=_SPINNER_TAIL_LINES)
    return bool(spinner_window and _BRAILLE_ACTIVE_SPINNER.search(spinner_window))


def _is_fatal_system_error(error_text: str | None) -> bool:
    """判断 ``SYSTEM ERROR_MESSAGE`` 文本是否属于断网/上游致命连接或资格校验错误（#160 / #126）。"""
    return bool(
        error_text
        and (
            _FATAL_NETWORK_ERROR_RE.search(error_text)
            or _ELIGIBILITY_FATAL_RE.search(error_text)
        )
    )


def _banner_marker_digest(banner: str) -> str:
    return hashlib.sha1(banner.encode("utf-8", errors="replace")).hexdigest()[:12]


def _extract_fatal_pane_banner(pane: str) -> str | None:
    """从底部控制/横幅区抽取结构化致命断网/上游资格校验报错行（避免正文散文与折行思考块误触发）。

    - 断网致命横幅（#160）：非活跃转轮、非忙态且无重试倒计时提示时抽取带前缀的致命网络报错行；
    - 上游资格校验失败横幅（#126，`⚠ Eligibility Check` / `Eligibility check failed`）：
      仅在确认重试已耗尽（无 retrying 提示）且终端停回就绪屏（`_READY`）时触发即时快败，
      避免命中上游 EOF 后每次白等 180 秒。
    """
    if not pane or _has_live_spinner(pane):
        return None
    is_ready = _READY.matches(pane)
    if not is_ready and is_terminal_busy(pane):
        return None
    candidate_lines = [
        ln.strip()
        for ln in _filter_dialog_tail_lines(pane, tail_lines=_NEEDS_INPUT_TAIL_LINES)
        if ln.strip()
    ]
    if not candidate_lines:
        return None

    # 存在重试倒计时/尝试提示时抑制早退（覆盖资格校验与瞬态断网重试，避免误杀）
    if any(_RETRYING_HINT_RE.search(ln) for ln in candidate_lines):
        return None

    # 1) 上游资格校验失败横幅（#126）：确认已停回就绪屏且不在重试中
    if is_ready:
        elig_indices = [
            idx
            for idx, ln in enumerate(candidate_lines)
            if _ELIGIBILITY_FATAL_RE.search(ln)
            and (
                _FATAL_BANNER_LINE_PREFIX_RE.match(ln)
                or ln.lower().startswith(("eligibility check", "failed eligibility check"))
            )
        ]
        if elig_indices:
            first_idx = elig_indices[0]
            parts: list[str] = [candidate_lines[first_idx]]
            for next_ln in candidate_lines[first_idx + 1 : first_idx + 3]:
                if next_ln in parts:
                    continue
                if (
                    _ELIGIBILITY_FATAL_RE.search(next_ln)
                    or _FATAL_NETWORK_ERROR_RE.search(next_ln)
                    or "eof" in next_ln.lower()
                ):
                    parts.append(next_ln)
            return " — ".join(parts)

    # 2) 致命断网/上游连接报错横幅（#160）
    for line in reversed(candidate_lines):
        if _FATAL_BANNER_LINE_PREFIX_RE.match(line) and _FATAL_NETWORK_ERROR_RE.search(line):
            return line
    return None
_IDLE_UNFINISHED_POLL_THRESHOLD = 3
_IDLE_UNFINISHED_POLLS: MutableMapping[TmuxAgentSession, tuple[str | None, int]] = WeakKeyDictionary()
# 轮询拍内 has_live_agent() 降频步长：当窗格仍显示活跃 agy TUI 时每 N 拍查一次，
# 将每 0.3s 拍的 tmux 子进程数从 3 次压缩至 1 次（仅 _wait_for_any 的单次 capture-pane）。
_LIVE_AGENT_POLL_STRIDE = 8
_LIVE_AGENT_POLL_CACHE: MutableMapping[TmuxAgentSession, tuple[int, bool | None]] = WeakKeyDictionary()


def _capture_pane_safe(session: Any, *, prefer_poll_cache: bool = False) -> str:
    if prefer_poll_cache:
        poll_pane_fn = getattr(session, "current_poll_pane", None)
        if callable(poll_pane_fn):
            cached = poll_pane_fn()
            if cached is not None:
                return str(cached)
    capture = getattr(session, "capture_pane", None)
    if not callable(capture):
        return ""
    try:
        return str(capture() or "")
    except Exception:
        return ""


def _has_live_agent_safe(session: Any) -> bool | None:
    fn = getattr(session, "has_live_agent", None)
    if not callable(fn):
        return None
    try:
        res = fn()
        return res if isinstance(res, bool) else None
    except Exception:
        return None


def _pane_looks_like_agy_ui(pane: str) -> bool:
    """判断当前窗格是否呈现正常 agy TUI 界面（忙碌态或底部 ? for shortcuts 就绪栏）。"""
    if not pane:
        return False
    if is_terminal_busy(pane):
        return True
    tail = _control_tail(pane)
    return bool(tail and _FOOTER_READY.matches(tail))


def _has_live_agent_throttled(session: Any, pane_now: str) -> bool | None:
    """在 ``_wait_for_any`` 轮询拍内对 ``has_live_agent()`` 降频；非轮询态或异常/空屏立即探测。"""
    seq_fn = getattr(session, "current_poll_seq", None)
    poll_seq = 0
    if callable(seq_fn):
        with contextlib.suppress(Exception):
            poll_seq = int(seq_fn() or 0)
    if poll_seq <= 0 or not _pane_looks_like_agy_ui(pane_now):
        res = _has_live_agent_safe(session)
        if poll_seq > 0:
            with contextlib.suppress(TypeError):
                _LIVE_AGENT_POLL_CACHE[session] = (poll_seq, res)
        return res

    try:
        last_entry = _LIVE_AGENT_POLL_CACHE.get(session)
    except TypeError:
        last_entry = None
    if last_entry is None:
        with contextlib.suppress(TypeError):
            _LIVE_AGENT_POLL_CACHE[session] = (poll_seq, True)
        return True
    last_seq, last_val = last_entry
    if (poll_seq - last_seq) < _LIVE_AGENT_POLL_STRIDE:
        return last_val
    res = _has_live_agent_safe(session)
    with contextlib.suppress(TypeError):
        _LIVE_AGENT_POLL_CACHE[session] = (poll_seq, res)
    return res


def _reset_idle_streak(session: Any) -> None:
    with contextlib.suppress(TypeError):
        _IDLE_UNFINISHED_POLLS.pop(session, None)


def _bump_idle_streak(session: Any, marker: str | None) -> int:
    try:
        prev_marker, prev_count = _IDLE_UNFINISHED_POLLS.get(session, (None, 0))
        next_count = (prev_count + 1) if prev_marker == marker else 1
        _IDLE_UNFINISHED_POLLS[session] = (marker, next_count)
        return next_count
    except TypeError:
        return _IDLE_UNFINISHED_POLL_THRESHOLD


def _completion_probe(session: TmuxAgentSession) -> CompletionVerdict | None:
    """权威完成探针：读 transcript 判本轮是否答完 + 取终答；顺手认领。

    复用 ``_wait_for_any`` 当拍已抓的窗格并对 ``has_live_agent()`` 降频，将单拍 tmux spawn
    从 3 次压至 1 次。尚无绑定时先做一次廉价认领再判。若进程已退回裸 shell 或连续空等在
    就绪态无回复且无挂起后台任务，及时收口为 ``error``/``needs_input``，避免空转超时。
    """
    pane_now = _capture_pane_safe(session, prefer_poll_cache=True)
    sid = _claim_once(session) or _bound_session_id(session)
    if sid is None:
        if _has_live_agent_throttled(session, pane_now) is False:
            if pane_now and _NEEDS_INPUT.matches(pane_now):
                return CompletionVerdict(
                    done=True,
                    text=_STARTUP_NEEDS_INPUT_NOTE,
                    marker="shell-exited-needs-input",
                    status="needs_input",
                )
            logger.warning(
                "agy foreground exited back to shell before session claim (session=%s)",
                getattr(session, "session_id", ""),
            )
            return CompletionVerdict(
                done=True,
                text=_STARTUP_EMPTY_EXIT_NOTE,
                marker="shell-exited-unclaimed",
                status="error",
            )
        fatal_banner = _extract_fatal_pane_banner(pane_now)
        if fatal_banner:
            _reset_idle_streak(session)
            logger.warning(
                "agy fatal error banner detected before session claim; failing fast (session=%s): %s",
                getattr(session, "session_id", ""),
                fatal_banner,
            )
            return CompletionVerdict(
                done=True,
                text=fatal_banner,
                marker=f"unclaimed:fatal-pane-error:{_banner_marker_digest(fatal_banner)}",
                status="error",
            )
        return None
    from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

    turn = get_kernel_session_adapter("agy").probe_turn_completion(
        sid, pane_text=pane_now or None
    )
    if turn is None or turn.unknown:
        if _has_live_agent_throttled(session, pane_now) is False:
            if pane_now and _NEEDS_INPUT.matches(pane_now):
                return CompletionVerdict(
                    done=True,
                    text=_STARTUP_NEEDS_INPUT_NOTE,
                    marker=f"{sid}:shell-exited-needs-input",
                    status="needs_input",
                )
            logger.warning(
                "agy foreground exited back to shell with no transcript turn (session=%s)",
                sid,
            )
            return CompletionVerdict(
                done=True,
                text=_STARTUP_EMPTY_EXIT_NOTE,
                marker=f"{sid}:shell-exited-no-turn",
                status="error",
            )
        fatal_banner = _extract_fatal_pane_banner(pane_now)
        if fatal_banner:
            _reset_idle_streak(session)
            logger.warning(
                "agy fatal error banner detected with no transcript turn; failing fast (session=%s): %s",
                sid,
                fatal_banner,
            )
            return CompletionVerdict(
                done=True,
                text=fatal_banner,
                marker=f"{sid}:fatal-pane-error:{_banner_marker_digest(fatal_banner)}",
                status="error",
            )
        return None
    if not turn.done:
        if _has_live_agent_throttled(session, pane_now) is False:
            _reset_idle_streak(session)
            if pane_now and _NEEDS_INPUT.matches(pane_now):
                return CompletionVerdict(
                    done=True,
                    text=turn.error or _STARTUP_NEEDS_INPUT_NOTE,
                    marker=f"{turn.turn_id or '0'}:shell-exited-needs-input",
                    status="needs_input",
                )
            logger.warning(
                "agy foreground exited back to shell mid-turn without reply (session=%s, turn=%s)",
                sid,
                turn.turn_id,
            )
            return CompletionVerdict(
                done=True,
                text=(
                    f"{_MID_TURN_EXIT_NOTE} (turn={turn.turn_id or '0'})"
                    + (f"：{turn.error}" if turn.error else "")
                ),
                marker=f"{turn.turn_id or '0'}:shell-exited",
                status="error",
            )
        if turn.error and any(
            _RETRYING_HINT_RE.search(line) for line in _filter_dialog_tail_lines(pane_now)
        ):
            _reset_idle_streak(session)
            return CompletionVerdict(done=False, text=None, marker=turn.turn_id)
        if turn.error and (
            (pane_now and _READY.matches(pane_now))
            or (_is_fatal_system_error(turn.error) and not _has_live_spinner(pane_now))
        ):
            _reset_idle_streak(session)
            from frago.agent_driver.startup_readiness import classify_turn_error_verdict

            v_status, v_reason = classify_turn_error_verdict("agy", turn.error)
            return CompletionVerdict(
                done=True,
                text=turn.error,
                marker=turn.turn_id,
                status=v_status,
                reason_code=v_reason,
            )
        fatal_banner = _extract_fatal_pane_banner(pane_now)
        if fatal_banner:
            _reset_idle_streak(session)
            logger.warning(
                "agy fatal error banner detected on pane; failing fast (session=%s, turn=%s): %s",
                sid,
                turn.turn_id,
                fatal_banner,
            )
            return CompletionVerdict(
                done=True,
                text=fatal_banner,
                marker=f"{turn.turn_id or '0'}:fatal-pane-error",
                status="error",
            )
        if pane_now and _NEEDS_INPUT.matches(pane_now):
            _reset_idle_streak(session)
            return CompletionVerdict(done=False, text=None, marker=turn.turn_id)
        if (
            not turn.pending_bg_tasks
            and pane_now
            and _READY.matches(pane_now)
            and not is_terminal_busy(pane_now)
        ):
            threshold = (
                _IDLE_UNFINISHED_POLL_THRESHOLD
                if hasattr(session, "_poll_interval_s")
                else 1
            )
            if _bump_idle_streak(session, turn.turn_id) >= threshold:
                _reset_idle_streak(session)
                logger.warning(
                    "agy turn returned to ready idle pane without assistant reply "
                    "(session=%s, turn=%s)",
                    sid,
                    turn.turn_id,
                )
                return CompletionVerdict(
                    done=True,
                    text=turn.error or _STARTUP_EMPTY_EXIT_NOTE,
                    marker=f"{turn.turn_id or '0'}:idle-empty-exit",
                    status="error",
                )
        else:
            _reset_idle_streak(session)
        return CompletionVerdict(done=False, text=None, marker=turn.turn_id)
    _reset_idle_streak(session)
    if turn.stale_bg_converged:
        if turn.stop_reason == "stale_bg_idle_timeout" or turn.error:
            logger.warning(
                "agy turn had stale pending_bg_tasks and remained dual-quiet without reply; "
                "finalizing error via adapter (session=%s, turn=%s)",
                sid,
                turn.turn_id,
            )
            return CompletionVerdict(
                done=True,
                text=turn.error or _PENDING_BG_IDLE_TIMEOUT_NOTE,
                marker=f"{turn.turn_id or '0'}:pending-bg-idle-timeout",
                status="error",
            )
        logger.warning(
            "agy turn had stale pending_bg_tasks and converged via adapter (%s); "
            "finalizing ok (session=%s, turn=%s)",
            turn.stop_reason,
            sid,
            turn.turn_id,
        )
        return CompletionVerdict(
            done=True,
            text=turn.final_text,
            marker=f"{turn.turn_id or '0'}:pending-bg-idle-complete",
            status="ok",
        )
    if turn.canceled or turn.turn_outcome == "canceled":
        logger.warning(
            "agy turn canceled mid-thinking (session=%s, turn=%s): %s",
            sid,
            turn.turn_id,
            turn.error,
        )
        return CompletionVerdict(
            done=True,
            text=turn.error or _TURN_CANCELED_NOTE,
            marker=f"{turn.turn_id or '0'}:turn-canceled",
            status="error",
        )
    if turn.error:
        logger.warning(
            "agy turn finished with hidden error (session=%s, turn=%s): %s",
            sid,
            turn.turn_id,
            turn.error,
        )
        from frago.agent_driver.startup_readiness import classify_turn_error_verdict

        v_status, v_reason = classify_turn_error_verdict("agy", turn.error)
        return CompletionVerdict(
            done=True,
            text=turn.error,
            marker=turn.turn_id,
            status=v_status,
            reason_code=v_reason,
        )
    if not turn.final_text.strip():
        if pane_now and _NEEDS_INPUT.matches(pane_now):
            return CompletionVerdict(
                done=True,
                text=_EMPTY_ANSWER_NOTE,
                marker=turn.turn_id,
                status="needs_input",
            )
        logger.warning(
            "agy turn finished with empty output (session=%s, turn=%s)", sid, turn.turn_id
        )
        return CompletionVerdict(
            done=True,
            text=_EMPTY_ANSWER_NOTE,
            marker=turn.turn_id,
            status="error",
        )
    return CompletionVerdict(done=True, text=turn.final_text, marker=turn.turn_id)


# ── 流式来源 ────────────────────────────────────────────────────────
class AgyTranscriptSource(JsonlTranscriptSource):
    """agy 的记录来源：优先 brain 下未截断的 ``transcript_full.jsonl`` 字节偏移增量读取。

    转录是 append-only 的 JSONL，claude 那套"文件 + 字节偏移"原样成立，故直接复用
    ``JsonlTranscriptSource``。此外做三处适配：

    - **会话编号不在文件名里**。文件名恒为 ``transcript_full.jsonl`` 或 ``transcript.jsonl``，
      编号在它上面两级那个目录名上（``brain/<编号>/.system_generated/logs/``），基类按 stem
      取的值不是会话编号，由知道自己在读哪一场的本类补上；
    - 每行转录里也没有编号（agy 只把它记在目录名与摘要库上），交给 adapter 之前先盖上去；
    - **首写窗口平滑升级**：若会话首拍刚落盘时仅见 ``transcript.jsonl``，随后约 1ms 内
      ``transcript_full.jsonl`` 出现，则按已消费物理行数对齐新文件偏移，既不重发旧行、
      也不遗漏后续完整行。
    """

    def __init__(self, session: TmuxAgentSession) -> None:
        super().__init__("agy", lambda: transcript_path_for(session))
        self._session = session
        self._consumed_lines = 0

    @property
    def native_session_id(self) -> str | None:
        return _bound_session_id(self._session)

    def _prepare(self, data: dict[str, Any]) -> dict[str, Any]:
        sid = self.native_session_id
        if sid is None or "session_id" in data:
            return data
        return {**data, "session_id": sid}

    @staticmethod
    def _offset_after_n_lines(path: Path, n_lines: int) -> int | None:
        if n_lines <= 0:
            return 0
        try:
            data = path.read_bytes()
        except OSError:
            return None
        pos = 0
        for _ in range(n_lines):
            nl = data.find(b"\n", pos)
            if nl == -1:
                return None
            pos = nl + 1
        return pos

    def _resolve_path(self) -> Path | None:
        prev_path = self._path
        try:
            candidate = self._path_provider()
        except Exception:
            logger.debug("agy transcript path_provider raised", exc_info=True)
            return self._path
        if candidate is None:
            return self._path
        if prev_path is not None and candidate != prev_path:
            if (
                prev_path.name == "transcript.jsonl"
                and candidate.name == "transcript_full.jsonl"
                and candidate.parent == prev_path.parent
            ):
                new_offset = self._offset_after_n_lines(candidate, self._consumed_lines)
                if new_offset is None:
                    return None
                self._path = candidate
                self._offset = new_offset
                return self._path
            self._path = candidate
            self._offset = 0
            self._consumed_lines = 0
            return self._path
        if prev_path is None:
            self._path = candidate
            self._offset = 0
            self._consumed_lines = 0
        return self._path

    def seek_to_end(self) -> None:
        super().seek_to_end()
        if self._path is None or self._offset <= 0:
            self._consumed_lines = 0
            return
        try:
            with self._path.open("rb") as fh:
                self._consumed_lines = fh.read(self._offset).count(b"\n")
        except OSError:
            self._consumed_lines = 0

    def poll_once(self) -> list[Any]:
        path = self._resolve_path()
        if path is None:
            return []
        before_offset = self._offset
        records = super().poll_once()
        after_offset = self._offset
        if self._path is not None:
            if self._path == path and after_offset > before_offset:
                try:
                    with path.open("rb") as fh:
                        fh.seek(before_offset)
                        self._consumed_lines += fh.read(after_offset - before_offset).count(b"\n")
                except OSError:
                    pass
            elif self._path != path:
                try:
                    with self._path.open("rb") as fh:
                        self._consumed_lines = fh.read(self._offset).count(b"\n")
                except OSError:
                    pass
        return records


def _transcript_source(session: TmuxAgentSession) -> AgyTranscriptSource:
    return AgyTranscriptSource(session)


# ── 读屏退路 ────────────────────────────────────────────────────────
_LAUNCH_ECHO = re.compile(r"agy\s+--dangerously-skip-permissions")


def _extract(delta: str) -> str:
    """从屏幕增量里抠答案。

    只在探针不可用时走这条路。剔掉边框、状态栏、按键提示与启动命令的回显——启动
    命令本身以 ``agy`` 开头，不剔的话它会被当成答案的第一行。
    """
    lines = [
        ln
        for ln in delta.splitlines()
        if not _CHROME_LINE.match(ln) and not _LAUNCH_ECHO.search(ln)
    ]
    return "\n".join(ln.strip() for ln in lines).strip()


# ── profile ─────────────────────────────────────────────────────────
#: agy 的端点覆盖开关，官方文档「将 CLI 指向自定义端点」一节给出的环境变量。
#: 它改的是**模型请求发往哪里**，协议仍是 Gemini 兼容。
_ENV_BASE_URL = "GOOGLE_GEMINI_BASE_URL"
#: 用 API 密钥跑（而非订阅登录态）时，密钥从这个环境变量读。
#: 官方原话：单独设它没有效果，必须同时把 settings.json 的 ``modelProvider`` 设成
#: ``gemini``；且它只读环境变量，NEVER 读 ``.env`` 文件（``GOOGLE_API_KEY`` 无效）。
_ENV_API_KEY = "GEMINI_API_KEY"
#: 配套的 provider 选择，落在 agy 自己的 settings.json 上。``gemini`` 是唯一接受的值。
_PROVIDER_GEMINI = "gemini"
#: agy 1.4.12 开放的三档固定上下文窗口（分别对应 1x / 1.3x / 1.8x 配额倍率）。
#: 填写这三个值以外的任何数值或百分比都会被客户端校验逻辑丢弃并回退到默认 256K。
AGY_CONTEXT_WINDOW_TIERS: tuple[str, ...] = ("256K", "512K", "900K")
AGY_CONTEXT_WINDOW_DEFAULT = "256K"
_TOKEN_TO_TIER: dict[int, str] = {
    256_000: "256K",
    512_000: "512K",
    900_000: "900K",
}
#: agy 1.4.12 允许切换上下文窗口的单模型白名单基名（先剥离末尾括号后缀再比对）。
_ARGON_BASE_MODEL = "Gemini 4 Argon"
_TRAILING_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")
#: 激活时 frago 可能改写的 settings.json 顶层键，用于首次接管备份与撤销还原。
_TAKEOVER_KEYS: tuple[str, ...] = ("modelProvider", "model", "contextWindow")


def normalize_agy_model_base(model: str | None) -> str:
    """按 agy 1.4.12 规则剥离模型显示名称末尾的括号后缀（如 ``Gemini 4 Argon (High)`` -> ``Gemini 4 Argon``）。"""
    if not model:
        return ""
    return _TRAILING_PAREN_RE.sub("", model.strip()).strip()


def supports_agy_context_window(model: str | None) -> bool:
    """检查模型是否属于 agy 1.4.12 允许切换三档上下文窗口的 Gemini 4 Argon 系列。"""
    base = normalize_agy_model_base(model)
    if not base:
        return False
    lowered = base.lower()
    return lowered == _ARGON_BASE_MODEL.lower() or lowered.startswith("gemini-4-argon")


def normalize_agy_context_window(value: str | int | None) -> str | None:
    """把输入规整为 agy 1.4.12 接受的三档常量（``256K`` / ``512K`` / ``900K``）；其余值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return _TOKEN_TO_TIER.get(value)
    text = str(value).strip().upper()
    if text in AGY_CONTEXT_WINDOW_TIERS:
        return text
    if text.isdigit():
        return _TOKEN_TO_TIER.get(int(text))
    return None


def resolve_profile_agy_context_window(profile: APIProfile) -> str | None:
    """从 profile 解析要写入 agy settings.json 的 ``contextWindow`` 档位。

    优先读取显式的 ``agy_context_window``（``256K`` / ``512K`` / ``900K``），未设时兼容
    ``context_window`` 刚好为 256000 / 512000 / 900000 的整数写法。
    """
    explicit = normalize_agy_context_window(getattr(profile, "agy_context_window", None))
    if explicit is not None:
        return explicit
    return normalize_agy_context_window(getattr(profile, "context_window", None))


def apply_agy_context_window(tier: str | int | None) -> str | None:
    """单独把三档 ``contextWindow`` 同步进 ``~/.gemini/antigravity-cli/settings.json``。

    不动 ``model``、``modelProvider``、``trustedWorkspaces`` 等其余字段，专供用户在
    WebUI profile 中切换 agy 三档上下文窗口时落地。传 ``None`` 或空串时移除
    ``contextWindow`` 键，恢复默认 256K 档位。
    """
    normalized = normalize_agy_context_window(tier)
    path = _settings_path()
    data = _load_settings(path)
    if data is None:
        logger.warning("agy settings at %s is not a JSON object; leaving it alone", path)
        return None
    if normalized is None:
        if "contextWindow" in data:
            data.pop("contextWindow", None)
            _write_settings(path, data)
        return None
    if data.get("contextWindow") != normalized:
        data["contextWindow"] = normalized
        _write_settings(path, data)
    return normalized


def _profile_env(profile: APIProfile) -> dict[str, str]:
    """把一条 profile 翻成 agy 的**会话级**注入环境变量。

    只影响 frago 起的这一个 tmux 会话，用户的 ``~/.gemini/antigravity-cli/settings.json``
    一个字不改；要改那份常驻配置是"激活"，走 ``_profile_apply``。

    ## 为什么是这两个变量、而不是照抄别家

    agy 的 profile 落地**横跨两处**，这与三家既有 driver 都不同：

    - 端点覆盖走**环境变量** ``GOOGLE_GEMINI_BASE_URL``（官方文档「将 CLI 指向自定义端点」）；
    - 密钥走**环境变量** ``GEMINI_API_KEY``，但它**必须**与 settings.json 里的
      ``modelProvider: "gemini"`` 配对才生效——官方明确写着「单独设置 GEMINI_API_KEY
      环境变量没有任何效果」。

    第二条是 agy 独有的坑：注入密钥而不设 provider，agy 会**照旧走订阅登录态**，端点
    也就没被真正用上。故本函数把 provider 一并处理（见 ``_profile_apply`` 与会话注入
    说明），并在密钥缺席时按订阅态实情处理，NEVER 产出一个"设了密钥却不用"的假象。

    没有密钥（例如只想换端点、仍走订阅登录态）时只注端点：那时 agy 用登录态去请求
    这个端点，这是官方支持的组合，不是残缺。
    """
    env: dict[str, str] = {}
    if profile.url:
        env[_ENV_BASE_URL] = profile.url
    if profile.api_key:
        env[_ENV_API_KEY] = profile.api_key
    return env


def _profile_model(profile: APIProfile) -> dict[str, Any]:
    """profile 里要写进 agy settings.json 的模型/provider/contextWindow 那几格。

    与 ``_profile_env`` 同源同字段，区别只是落点。只有走 API 密钥时才需要写
    ``modelProvider``——它是"用密钥而非订阅"的总开关，缺了它密钥不生效。
    ``contextWindow`` 仅在解析出合法三档（``256K`` / ``512K`` / ``900K``）时写入。
    """
    patch: dict[str, Any] = {}
    if profile.api_key:
        patch["modelProvider"] = _PROVIDER_GEMINI
    if profile.default_model:
        patch["model"] = profile.default_model
    tier = resolve_profile_agy_context_window(profile)
    if tier:
        patch["contextWindow"] = tier
    return patch


def _profile_apply(profile: APIProfile) -> None:
    """激活到 agy：把这条 profile 写进它的 ``~/.gemini/antigravity-cli/settings.json``。

    **只增/改 frago 自己那几个键**（``modelProvider`` / ``model`` / ``contextWindow``），用户的
    ``colorScheme``、``trustedWorkspaces`` 与其余键逐键原样保留——这与
    ``_ensure_workspace_trusted`` 改写同一份文件时的纪律一致，两处 MUST 用同一种
    合并方式，否则激活 profile 会把用户的信任名单抹掉。

    接管前把被动过的键的原值备份，撤销时还原（与 codex 同一套 ``profile_target_backup``）。
    取不到密钥时不写 ``modelProvider``：那会让 agy 变成"设了 provider 却没密钥"，
    官方文档说这种组合**CLI 直接起不来**——比不激活坏得多。
    """
    from frago.init import profile_target_backup

    path = _settings_path()
    data = _load_settings(path)
    if data is None:
        logger.warning("agy settings at %s is not a JSON object; leaving it alone", path)
        return

    patch = _profile_model(profile)
    if not profile_target_backup.has("agy"):
        profile_target_backup.remember(
            "agy", {k: data.get(k) for k in (*_TAKEOVER_KEYS, *patch)}
        )

    if "contextWindow" not in patch:
        data.pop("contextWindow", None)
    data.update(patch)
    _write_settings(path, data)


def _profile_revert() -> None:
    """取消激活：把 frago 写进去的那几格还原成接管前的样子。

    有备份就抄回去；被改的键原本不存在（``None``）则删掉——留一个
    ``modelProvider: "gemini"`` 而环境里没有密钥，agy 下次启动直接起不来。
    """
    from frago.init import profile_target_backup

    previous = profile_target_backup.take("agy")
    if previous is None:
        return
    path = _settings_path()
    data = _load_settings(path)
    if data is None:
        return
    for key, value in previous.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    _write_settings(path, data)


def _write_settings(path: Path, data: dict[str, Any]) -> None:
    """原子写回 agy 的 settings.json（与 ``_ensure_workspace_trusted`` 同一套手法）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


_FALLBACK_KNOWN_MODELS: tuple[str, ...] = (
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-4-carbon-high",
    "gemini-4-carbon-medium",
    "claude-opus-5-5-high",
    "claude-opus-5-5-medium",
    "claude-sonnet-5-5-high",
    "claude-sonnet-5-5-medium",
)


def _native_model_apply(model: str | None) -> None:
    """原生登录态下仅原子更新 ``~/.gemini/antigravity-cli/settings.json`` 顶层 ``model`` 键。

    严禁触碰 ``modelProvider`` / ``trustedWorkspaces`` / ``contextWindow`` 等其余键。
    ``model`` 为 None 或空串时移除 ``model`` 键（交由 agy 默认）。
    """
    path = _settings_path()
    data = _load_settings(path)
    if data is None:
        logger.warning("agy settings at %s is not a JSON object; leaving it alone", path)
        return
    cleaned = (model or "").strip()
    if cleaned:
        data["model"] = cleaned
    else:
        data.pop("model", None)
    _write_settings(path, data)


def _read_native_model() -> str | None:
    """只读探测 ``~/.gemini/antigravity-cli/settings.json`` 当前的顶层 ``model`` 值。"""
    data = _load_settings(_settings_path())
    if not isinstance(data, dict):
        return None
    raw = data.get("model")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _parse_agy_models_output(stdout: str) -> list[dict[str, str]]:
    """解析 ``agy models`` 输出的 ``<model_id>\\t<Display Name>`` 列表。"""
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "\t" in stripped:
            model_id, label = stripped.split("\t", 1)
        else:
            parts = re.split(r"\s{2,}", stripped, maxsplit=1)
            model_id = parts[0]
            label = parts[1] if len(parts) > 1 else parts[0]
        model_id = model_id.strip()
        label = label.strip() or model_id
        if not model_id or model_id in seen:
            continue
        # 跳过可能的表头或分隔线
        if model_id.lower() in ("id", "model", "model_id") or set(model_id) <= {"-", "=", "_"}:
            continue
        seen.add(model_id)
        items.append({"id": model_id, "label": label})
    return items


def _list_native_models() -> list[dict[str, str]]:
    """执行 ``agy models``（超时 5s）拉取实时可用模型，失败时降级到 ``_FALLBACK_KNOWN_MODELS``。"""
    exe = _locate() or "agy"
    try:
        proc = subprocess.run(
            [exe, "models"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            parsed = _parse_agy_models_output(proc.stdout)
            if parsed:
                return parsed
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("agy models failed, falling back to static list: %s", exc)
    return [{"id": m, "label": m} for m in _FALLBACK_KNOWN_MODELS]


register_driver(
    AgentDriver(
        agent_type="agy",
        launch_command=_launch,
        display_name="Antigravity CLI",
        locate=_locate,
        # 编号由 agy 自己分配：它没有"用调用方给的 id 新建会话"的开关（对比 claude 的
        # ``--session-id``），续接只认 ``--conversation <编号>``。页面新建一场 agy
        # 会话时，编号得等会话起来后认领。
        accepts_session_id=False,
        # 后两者是鸭子兼容 PaneMatcher 的对象：三态的分界要"状态栏在 AND 没在忙"这样
        # 的合取，单条正则表达不了。mypy 认不出这层兼容，故标 ignore（codex 那边是
        # 同一处摩擦，只是它没标）。
        ready_signal=_READY,  # type: ignore[arg-type]
        submit=_submit,
        done_signal=_DONE,  # type: ignore[arg-type]
        extract=_extract,
        clear_input=_clear_input,
        needs_input_signal=_NEEDS_INPUT,  # type: ignore[arg-type]
        completion_probe=_completion_probe,
        work_before_done=True,
        transcript_source=_transcript_source,
        # 会话级注入：只影响 frago 起的这一个 tmux 会话，用户的 agy 配置一个字不改
        # （与 opencode 的 ``OPENCODE_CONFIG_CONTENT`` 同一条纪律）。
        profile_env=_profile_env,
        # "激活"落到 agy 自己的 settings.json，人自己敲 agy 起的会话同样生效。
        # 与 ``profile_env`` 同源同字段，两处 MUST 一致，否则"激活了"和"worker 跑的"
        # 是两个端点。
        profile_apply=_profile_apply,
        profile_revert=_profile_revert,
        native_model_apply=_native_model_apply,
        list_native_models=_list_native_models,
        read_native_model=_read_native_model,
        # agy 只讲 Gemini 协议，不接受 Anthropic 那套通道。
        profile_protocol="gemini",
        profile_mode="file_and_env",
        is_busy=is_terminal_busy,
        # 名单由 agy 自己的服务端下发（``agy models``），这里仅作离线兜底。
        known_models=_FALLBACK_KNOWN_MODELS,
        cold_start_spec=_AGY_COLD_START_SPEC,
        startup_readiness=_AGY_STARTUP_READINESS_SPEC,
    )
)
