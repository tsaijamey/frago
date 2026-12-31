"""claude (Claude Code) TUI driver。

claude 的特异性：单 Enter 提交；就绪以输入框提示符为信号。完成判定要兼顾当前
claude（v2.1.x，提示符是 ``❯``）的关键行为——思考期间空输入框 ``❯ `` 持续显示，
spinner 在其上方独立成行。若只认"提示符出现"会在提交后立刻误判完成。故完成条件
收紧为：提示符在 AND pane 不含忙碌标记。
extract 擦掉 TUI 边框、侧栏、页脚等视觉 chrome，只留答案文本。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
from frago.agent_driver.tmux_session import TmuxAgentSession, TmuxSendError
from frago.agent_driver.transcript_source import JsonlTranscriptSource
from frago.compat import find_claude_cli
from frago.session import transcript_completion as tc_mod

if TYPE_CHECKING:
    from frago.init.profile_manager import APIProfile

logger = logging.getLogger(__name__)

# 把 frago 自己的 session_id 确定性映射成一个合法 claude session uuid。launch 用它
# 传 ``--session-id``，探针用它定位 jsonl——两端同一派生，路径在起会话那刻就锁定。
_CLAUDE_SID_NS = uuid.UUID("6f4d2c1a-0b3e-4a5d-8c7b-9e0f1a2b3c4d")


def claude_session_uuid(frago_session_id: str) -> str:
    """frago 那一侧的编号 → claude 那一侧的会话编号。派生规则只有这一处。

    公开是因为 driver 之外也要问同一个问题：起 worker 时要把"这场会话在 claude 那边叫
    什么"记进账本，界面才认得出它是谁派出去的（见 ``frago.session.session_origin``）。
    抄第二份的话，哪天命名空间一改，界面上的父子关系会安静地全部对不上。
    """
    return str(uuid.uuid5(_CLAUDE_SID_NS, frago_session_id))


def session_id_for(session_id: str, *, native: bool) -> str:
    """这场会话在 claude 那边的真实编号。

    ``native=True`` 是"编号本来就是 claude 的"（``--resume`` 续接、页面新建时先 mint 好的
    那个），原样用；否则是 frago 自己的编号，要派生一次。``_launch`` 与
    ``transcript_path_for`` 的二分与这里同源。
    """
    return session_id if native else claude_session_uuid(session_id)


# claude TUI 底部输入框提示符行。当前 claude 用 ``❯``，旧版本用 ``>``，两者都认。
# 一轮答完回到此态。注意：scrollback 里 shell 回显的启动命令行（``❯ claude …``）也
# 命中本式，故仅用于"完成"判定（叠加非忙碌条件兜底），NEVER 单独用于就绪判定。
_PROMPT_BOX = PaneMatcher(name="claude-prompt", pattern=r"(?m)^\s*│?\s*[>❯]\s")

# 空输入框里那行灰色提示。claude 2.1.284 起，输入框空着时不再是一片空白，而是渲染
# 一句占位提示——``❯ Try "edit <filepath> to..."``（2026-09-29 原生 Windows 抓屏实测，
# ``❯`` 与提示之间是 nbsp）。这句话的形状是写死在 claude 里的：八句候选各自不同，但
# 外层永远是 ``Try "…"``，且只在缓冲区为空时才渲染（键入任何字符即消失）。所以"框里
# 只有这句提示"与"框是空的"是同一件事，判就绪、判提交、判空闲都该认它。
#
# 就绪判定（``_ClaudeReady``）先经 ``blank_dim_runs`` 把暗色输入提示/建议抹成空再套
# 本式；这里仍兜底认这句提示的纯文本形状，读屏拿不到颜色（原生 Windows 移植版 tmux）
# 时就靠它，否则会话干等到 ``open()`` 超时、以 ``TmuxStartupError`` 收场。
_INPUT_HINT = r'Try\s+"[^"\n]*"'

# 就绪信号：claude 输入框**空载**——``❯`` 后整行无内容，或只剩上面那句占位提示。
# 区别于 shell 回显的 ``❯ claude --dangerously-skip-permissions``（``❯`` 后有命令
# 文本），避免在 TUI 尚未可交互时就误判就绪、过早投喂导致 Enter 被吞、prompt 永不提交。
_READY_BOX = PaneMatcher(
    name="claude-ready",
    pattern=rf"(?m)^\s*│?\s*[>❯](?:\s*$|\s*{_INPUT_HINT}\s*$)",
)

# 启动期的致命失败：claude 报完这一句就退出，pane 落回 shell。
#
# 两句都是 launch 分岔判错时的必然结果（见 ``_launch`` 的 resume/--session-id 二分）：
# 对不存在的会话用 ``--resume`` 得到前者，对已存在的会话用 ``--session-id`` 得到后者。
#
# **为什么光有就绪判据不够。** ``_READY_BOX`` 认的是「``❯`` 后整行为空」——那正是
# claude v2.1.x 输入框的样子（横线 + ``❯ `` + 横线）。可**裸 zsh 提示符长得一模一样**：
# 20260902 实测，``❯ \n`` 这一行 ``_READY_BOX`` 命中。本机的 starship 在行尾还画了个
# ``─╯`` 才侥幸不命中，换一套提示符主题（pure / spaceship / 裸 ``PROMPT='❯ '``）就会
# 命中——于是 claude 已经退出、pane 上只剩 shell，frago 却判它就绪，把用户那句话打进
# shell 并按下 Enter。**那句话会被当成命令执行。**
#
# 这就是同月在 codex driver 上实测到的同一类事故（那边是单写者锁失败），只是 claude
# 这边的触发条件多一个「提示符主题恰好是裸的」。判据加在这里，不再赌主题。
_FATAL_STARTUP = re.compile(
    r"(?i)no conversation found with session id"
    r"|session id\s+\S+\s+is already in use"
)


class _ClaudeReady:
    """就绪 = 空输入框在 **且** 屏上没有启动失败。鸭子兼容 ``PaneMatcher``。

    **空输入框那半句先经 ``blank_dim_runs`` 抹掉暗色字。** claude 2026-09-25 自动升
    2.1.282 之后，输入框没字时会显示一句灰色输入提示（``❯ Try "fix typecheck
    errors"``），答完还有灰色建议——都是 SGR 2 暗色字，都不是人打进去的。不带颜色
    读屏（``open()`` 缺省喂纯文本），它们看起来就是框里有字，``_READY_BOX`` 永不命中、
    30 秒后误判启动失败。本 driver 置了 ``ready_signal_ansi``，``open()`` 等就绪那一路
    带颜色抓屏喂进来，这里先抹暗色再判空。

    **启动失败那半句在去掉颜色的纯文本上认**（``strip_ansi`` 而非 ``blank_dim_runs``）：
    错误字样若自己也带暗色，抹空会把要认的字一起抹掉。

    只作为 driver 对外的 ``ready_signal``。模块内那两处「输入框空没空」的判断
    （``_clear_input`` / ``_submitted``）仍直接用 ``_READY_BOX``——它们问的是别的问题，
    不该被启动失败这件事影响。
    """

    name = "claude-ready"

    def matches(self, text: str) -> bool:
        return _READY_BOX.matches(blank_dim_runs(text)) and _FATAL_STARTUP.search(
            strip_ansi(text)
        ) is None


_READY = _ClaudeReady()

# 忙碌标记：思考期间 pane 会出现下列之一，三者任一命中即视为"仍在忙"。
#   1. ``esc to interrupt`` —— 可中断提示行。
#   2. 括号内计时 ``(12s`` / ``(running stop hook · 4s`` —— 注意完成后的摘要行
#      形如 ``✻ Cogitated for 5s`` 不带括号，故只认带 ``(`` 的计时，避免误判。
#   3. token 计数 ``↑ 0.3k tokens`` / ``↓ 7 tokens``。
#   4. 以 spinner 字形起头且带省略号 ``…`` 的转轮行（如 ``✽ Propagating…``）；
#      要求 ``…`` 在同一行，规避完成摘要行（无 ``…``）与答案文本的误命中。
_BUSY = re.compile(
    r"esc to interrupt"
    r"|\(\s*\d+(?:\.\d+)?s\b"
    r"|[↑↓]\s*[\d.,]+\s*k?\s*tokens"
    r"|^\s*[✻✽✶✢✳✺✷✸✹✦·*∗•◦⠋⠙⠹⠸⠼⠴⠦⠧][^\n]*…",
    re.MULTILINE,
)

# 视觉装饰行：边框字符、侧栏提示、底部快捷键页脚、完成摘要 spinner 行。
_CHROME_LINE = re.compile(
    r"^\s*(?:[╭╮╯╰│─┌┐└┘├┤┬┴┼]|✻|✽|✶|✢|✳|✺|⏵|\?|—\s*for shortcuts|esc to interrupt)",
)

# 阻断门 needs_input：撞上即判本轮为 needs_input，把"需要你选/确认"投递回 chat，
# 不静默挂到超时。PA 会话两条 claude 启动路径都带 ``--dangerously-skip-permissions``，
# 权限确认菜单本就被跳过，不是靶子。真正还会卡住本轮、要人介入的只剩两类：
#   ① 认证墙 / API 鉴权失败——未登录、token 过期、key 失效、余额不足（参照 codex
#      ``_AUTH_WALL``）。命中即需人去登录/换 key。
#   ② agent 自己抛的编号选择 / 澄清菜单——claude 把可选项渲染成带 ``❯`` 光标的编号
#      行（``❯ 1.`` / ``❯ 2.``）。MUST 不误命中正常空输入框 ``_READY_BOX``（``❯ ``
#      行尾为空）与本轮答案正文：故要求 ``❯`` 后紧跟「数字 + ``.`` 或 ``)``」。
# claude 有 transcript 完成探针，``_ok`` 采信 JSONL 权威信号；菜单/认证墙下本轮
# transcript 不会推进，``_ok`` 为假，needs_input 才得以命中，不会被 pane done 抢先。
# 注意 NEVER 放裸 ``/login``：claude 启动横幅有良性续期提示 ``⚠ Your login
# expires in N days · run /login to renew``，横幅还在屏上时任何 send 都会被
# 裸 ``/login`` 当帧误判成认证墙、提前以 needs_input 返回（20260717 live 排查：
# send 返回的"答案"是横幅期 pane 里的 Tip 行）。只认带明确失败语义的组合。
_NEEDS_INPUT_TAIL_LINES = 15
_AUTH_WALL_PAT = (
    r"invalid api key|api key.*(?:invalid|expired)|please run\s*/login"
    r"|not\s+logged\s+in"
    r"|(?:(?:http|api|status|error)[\s:(-]*401\b|\b401\s+unauthorized\b|\berror\s*[:：]\s*unauthorized\b)"
    r"|authentication\s+failed"
    r"|credit balance is too low|sign\s+in\s+to\s+continue"
)
_SELECT_MENU_PAT = r"^\s*│?\s*❯\s+\d+[.)]\s"
# 启动失败那两句也进这道门：它比就绪那道闸晚一步，但它是在**轮询里**反复看的，
# 所以就算错误行比就绪信号晚上屏（codex 那边实测到的时序），这一轮也会在几百毫秒内
# 以 needs_input 收场，而不是空等到超时。
_FATAL_STARTUP_PAT = (
    r"no conversation found with session id|session id\s+\S+\s+is already in use"
)
_NEEDS_INPUT_PATTERN = re.compile(
    rf"(?i:{_AUTH_WALL_PAT}|{_FATAL_STARTUP_PAT})|{_SELECT_MENU_PAT}",
    re.MULTILINE,
)
# 助手正文 / 工具调用 / 思考输出 / Read 行号输出行，绝不作为人工阻断信号（#174）。
_NEEDS_INPUT_NON_DIALOG_LINE = re.compile(
    r"^\s*(?:⏺|⎿|●|○\s+Thought\b|\d+\s*[│|→])"
)


def _control_tail(text: str, lines: int = _NEEDS_INPUT_TAIL_LINES) -> str:
    """截取去除尾部空行后的底部控制区窗口，避免上方滚屏代码/日志误触发阻断门。"""
    raw_lines = text.splitlines()
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    if not raw_lines:
        return ""
    return "\n".join(raw_lines[-lines:])


class _ClaudeNeedsInput:
    """受控人工阻塞信号：忙碌态抑制 + 底部控制区切片 + 过滤思考/工具输出行（#174）。"""

    name = "claude-needs-input"

    def matches(self, text: str) -> bool:
        if not text:
            return False
        if is_terminal_busy(text):
            return False
        tail = _control_tail(text, lines=_NEEDS_INPUT_TAIL_LINES)
        if not tail:
            return False
        candidate_lines = [
            ln for ln in tail.splitlines() if not _NEEDS_INPUT_NON_DIALOG_LINE.match(ln)
        ]
        if not candidate_lines:
            return False
        return bool(_NEEDS_INPUT_PATTERN.search("\n".join(candidate_lines)))


_NEEDS_INPUT = _ClaudeNeedsInput()

# 真空闲判定（spec 20260627 Phase 6）用到的两个独立结构信号——与 ``_BUSY`` 互补：
#   ① spinner/工作转轮：claude 干活时在输入框上方独立成行渲染 spinner 字形 +
#      进行时态动词（``✻ Cogitating…`` / ``✶ Brewing…`` / ``✳ Baking…``）。它的
#      「存在=在忙」。``_BUSY`` 已认带 ``…`` 的转轮行，这里单列一个语义化 matcher
#      供 ``is_truly_idle`` 直接复用，命名表达「spinner 在 = 仍在思考」。
_WORKING = PaneMatcher(
    name="claude-working",
    pattern=r"(?m)^\s*[✻✽✶✢✳✺✷✸✹✦·*∗•◦⠋⠙⠹⠸⠼⠴⠦⠧][^\n]*…",
)
#   ② 后台 shell 仍在跑：claude 把活派给后台 shell（bash run_in_background）时，
#      pane 会出现 ``shell still running`` / ``shells still running`` 提示。它在 =
#      后台 worker 没干完，绝不能当空闲回收 / 插话喂下一条。
_SHELL_RUNNING = re.compile(r"shells?\s+still\s+running", re.IGNORECASE)

# 带颜色读屏（``capture-pane -e``）里的一段转义。只有 SGR（``…m``）改字形，其余
# （光标移动、OSC 标题等）对「屏上写着什么」没有意义，直接丢掉。
_ANSI = re.compile(
    r"\x1b\[([0-9;:?]*)([A-Za-z])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]"
)


def strip_ansi(ansi: str) -> str:
    """带颜色的屏面去掉全部转义，得到与 ``capture-pane -p``（不带 ``-e``）一样的文字。"""
    return _ANSI.sub("", ansi)


def blank_dim_runs(ansi: str) -> str:
    """把带颜色的屏面还原成纯文本，**暗色（SGR 2）的字换成空格**。

    Claude Code 答完会在空输入框里放一句灰色建议（``❯ A, go ahead``），输入框没字时
    还有一句灰色的输入提示——两者都是暗色字，都不是人打进去的。不带颜色读屏，它们
    看起来就是输入框里有字，``_READY_BOX`` 判没就绪，一场明明停在输入框等人的会话
    被当成在忙。

    光标压在输入提示第一个字上时，那个字是反显（SGR 7）而不是暗色：紧跟着暗色段的
    反显字同样当空。人自己打的字不是暗色，原样保留——只有它们能让输入框「非空」。
    """
    out: list[str] = []
    dim = False
    reverse = False
    # 反显字先挂起，看它后面紧跟的是不是暗色再决定去留
    pending: list[str] = []

    def flush(blank: bool) -> None:
        out.extend(" " if (blank and not c.isspace()) else c for c in pending)
        pending.clear()

    def emit(text: str) -> None:
        for c in text:
            if c == "\n":
                flush(False)
                out.append(c)
            elif reverse:
                pending.append(c)
            else:
                if pending:
                    flush(dim)
                out.append(" " if (dim and not c.isspace()) else c)

    pos = 0
    for m in _ANSI.finditer(ansi):
        emit(ansi[pos : m.start()])
        pos = m.end()
        if m.group(2) != "m":
            continue
        params = (m.group(1) or "0").replace(":", ";").split(";")
        i = 0
        while i < len(params):
            p = params[i] or "0"
            if p == "0":
                dim = reverse = False
            elif p == "2":
                dim = True
            elif p == "22":
                dim = False
            elif p == "7":
                reverse = True
            elif p == "27":
                reverse = False
            elif p in ("38", "48", "58") and i + 1 < len(params):
                # 扩展色的参数跟在后面（5;n 或 2;r;g;b），不能当成独立的 SGR 码读
                i += 2 if params[i + 1] == "5" else 4
            i += 1
    emit(ansi[pos:])
    flush(False)
    return "".join(out)


def awaiting_input(pane_ansi: str) -> bool:
    """这场 Claude Code 是不是停在待输入态、等人说下一句。

    就绪判据与驱动投喂前的那一道同源：没有转轮 / 计时 / token 计数，没有后台 shell
    没回来，没有编号菜单，没有启动失败，且输入框那一行 ``❯`` 后为空。多出来的只有
    一步——**先把暗色字抹成空**（见 ``blank_dim_runs``），否则答完后的灰色建议和
    输入提示会让它永远判「输入框里有字」。

    只给 webUI 的「For you」用。驱动自己决定何时投喂仍走原判据，这里不改它。
    """
    # 忙碌标记（``esc to interrupt``、计时）本身常是暗色字：它们要在原文上认，
    # 只有「输入框空没空」这一问用抹过暗色的那份
    plain = strip_ansi(pane_ansi)
    if _BUSY.search(plain) is not None or _WORKING.matches(plain):
        return False
    if _SHELL_RUNNING.search(plain) is not None:
        return False
    if re.search(_SELECT_MENU_PAT, plain, re.MULTILINE) is not None:
        return False
    if _FATAL_STARTUP.search(plain) is not None:
        return False
    return _READY_BOX.matches(blank_dim_runs(pane_ansi))

# 提交后确认进入忙碌态的最大轮询次数。跨过"提交到开始思考"的极短空窗，避免
# done 检测在空窗里误触（彼时提示符已在、忙碌标记尚未出现）。生产按 session
# 的 poll_interval 真实间隔轮询；单测注入 no-op sleep，N 次瞬间走完。
_BUSY_CONFIRM_POLLS = 24

# 粘贴突发结束到发 Enter 的静置秒数。claude TUI 把紧随粘贴到达的 Enter 当成粘贴
# 内容里的换行而非提交，长消息会整段滞留输入框。单测注入 no-op sleep 不受影响。
_PASTE_SETTLE_S = 2.0

# Enter 发出后验证"确已提交"的轮询次数与重发上限。静置 2 秒并不根治粘贴检测吞
# Enter（偶发仍会把 Enter 当换行），文本一旦滞留输入框，_READY_BOX 永不再匹配，
# 上层 ready 检查永远失败——会话不可恢复地死锁。验证信号分两档：
#   1. transcript JSONL 可定位时采信权威信号——Enter 真落地 = 本轮用户消息被追加、
#      文件立刻变长。pane 启发式（输入框回空 / 忙碌标记）在真实 TUI 有竞态：Enter
#      被粘贴检测吞掉的同时 TUI 整框重绘，输入框短暂呈空、随即被余波填回，读屏
#      恰落在空窗帧就误判"已提交"（20260717 live 复现的死锁根因之一）。
#   2. transcript 定位不到（首启 jsonl 未生成 / 单测 fake runner）才退回 pane
#      启发式：输入框回空（_READY_BOX）或忙碌标记出现（_BUSY）任一命中即算提交。
# 若干轮都确认不了则判 Enter 被吞，重发一次再验，重试上限 2 次。
_SUBMIT_VERIFY_POLLS = 12
_ENTER_RETRIES = 2


class _ClaudeDone:
    """claude 完成判定：提示符框在 AND pane 不含忙碌标记。

    driver 主路径只用到 ``.matches(text)``，与 PaneMatcher 鸭子兼容。
    """

    name = "claude-done"

    def matches(self, text: str) -> bool:
        return _PROMPT_BOX.matches(text) and _BUSY.search(text) is None


_DONE = _ClaudeDone()


def _claude_config_path() -> Path:
    """claude 存 per-project 信任记录的文件（``~/.claude.json``）。

    ``CLAUDE_CONFIG_DIR`` 若设置，claude 把整套配置（含这份 json）挪到那个目录下，
    这里跟着走，免得往一个 claude 根本不读的路径写信任、菜单照旧弹。
    """
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(override).expanduser() if override else Path.home()
    return base / ".claude.json"


def _claude_settings_path() -> Path:
    """claude 存用户级设置的文件（``~/.claude/settings.json``）。

    与 :func:`_claude_config_path` 是两份不同的东西：那个是 ``~/.claude.json``（存
    per-project 状态），这个是设置。``CLAUDE_CONFIG_DIR`` 若设置，两者都挪到那个目录下。
    """
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(override).expanduser() if override else Path.home() / ".claude"
    return base / "settings.json"


#: claude 记「这把自定义密钥我同意过」时只存 key 的末尾这么多个字符——官方鉴权文档与
#: ``~/.claude.json`` 的 ``customApiKeyResponses`` 都是这个判据。
_API_KEY_APPROVAL_TAIL = 20

#: 可能被 claude 当成「自定义密钥」而拦一屏确认的两个环境变量。两档对应两种认证头，
#: 按 key 前缀 / 端点主机名二选一（见 configurator 的 ``build_claude_env_config``）：
#: 密钥头那一档用前者，授权头那一档（腾讯 / OpenRouter）用后者。确认框实测只在密钥头
#: 那一档复现过；授权头一档一并登记，依据是本机当前生效的那把 ``ANTHROPIC_AUTH_TOKEN``
#: 末尾 20 位就躺在已同意名单里（2026-10-14 看到），说明它也是会被 claude 拿去登记的东西。
#: 多登记一条无害——登的就是用户自己选的那把；漏登记才会卡会话。
_CREDENTIAL_ENV_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def _claude_settings_env() -> dict[str, str]:
    """claude 自己设置文件里配着的那份 ``env``，读不到就是空表。

    为什么要看这里：主角色绑一条连接时，key 是写进这份设置、由 claude 自己读的，
    会话环境里看不到它（worker 那条路才经 tmux ``-e`` 注进会话环境）。只看会话环境
    会漏掉前者——2026-10-14 那次会话卡在确认框，key 正是从这份设置里来的。
    """
    try:
        data = json.loads(_claude_settings_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    env = data.get("env")
    if not isinstance(env, dict):
        return {}
    return {k: v for k, v in env.items() if isinstance(v, str) and v}


def _ensure_dangerous_mode_prompt_skipped() -> None:
    """起 TUI 前让 claude 别弹那张"Bypass Permissions mode"一次性确认屏。

    哪个环节出事、当事人看到什么：frago 起 claude 一律带
    ``--dangerously-skip-permissions``。这个 flag 在一台还没确认过危险模式的机器上
    会让 TUI 先拦一屏警告菜单（``❯ No, exit`` / ``Yes, I accept``），要人按一次键。
    就绪信号（空输入框）永不匹配这一屏，会话干等到 ``open()`` 超时、以
    ``TmuxStartupError`` 收场，页面上只剩一句"never reached ready signal"——看不出
    是在等人按键（2026-09-29 原生 Windows 实测；任何全新机器都会中招，与平台无关）。

    这道确认与工作区信任是两件独立的事：信任记在 ``~/.claude.json`` 的 projects 里
    （见 :func:`_ensure_workspace_trusted`），而这一屏由设置里的
    ``skipDangerousModePermissionPrompt`` 决定问不问。用户装 frago 并用它派活，本身
    就是在选择让 agent 免确认地跑，所以这里把那个键幂等补上。

    只补缺、不覆盖任何已有设置；已经是 True 就一个字节都不写。写失败绝不阻断启动
    ——最坏回到现状（菜单照弹），而不是让一次设置写错把启动整个打死。
    """
    try:
        path = _claude_settings_path()
        data: dict = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                # 读不动就不写：这份文件里有用户的 hooks / model / 主题，宁可让菜单
                # 照弹，也 NEVER 拿一份空表去顶替它。
                return
        if data.get("skipDangerousModePermissionPrompt") is True:
            return
        data["skipDangerousModePermissionPrompt"] = True
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(path))
    except Exception:  # 设置预写尽力而为，NEVER 让它把 launch 打死
        logger.warning("could not pre-accept claude dangerous mode prompt", exc_info=True)


def _ensure_workspace_trusted(cwd: str) -> None:
    """起 TUI 前把 ``cwd`` 标记为已信任，好让 claude 不弹一次性"信任此文件夹"菜单。

    哪个环节出事、当事人看到什么：交互式 TUI 下，claude 对任何还没被信任过的工作
    目录都会先拦一道 workspace-trust 菜单（``❯ 1. Yes, I trust this folder`` /
    ``2. No, exit``）。这道菜单只有在非交互 ``-p`` 模式下才自动跳过，
    ``--dangerously-skip-permissions`` 也不含它。frago 恰恰用交互式 TUI 驱动 claude：
    菜单必现，而就绪信号（空输入框 ``❯ ``）永不匹配这一屏，会话干等到 ``open()`` 的
    超时、以 ``TmuxStartupError`` 收场——这正是"新用户第一次跑 ``frago agent`` 卡死、
    且报错空白"的根因，谁都会中招（HOME 或任意没手动进过的项目目录都算未信任）。

    用户主动在某目录跑 ``frago agent`` 本就等于信任它，故起会话前把这份信任幂等写进
    claude 自己的登记——``~/.claude.json`` 的
    ``projects[<realpath>].hasTrustDialogAccepted``，也就是用户手点 "Yes" 会落的同一
    个字段，菜单于是不再出现。

    写失败绝不阻断启动：读不到/写不了配置时最坏是菜单照常弹（与现状一致），而不是
    让一次配置写错把 agent 启动整个打死。只在"值确实要从非 True 变成 True"时才写，
    走临时文件 + 原子替换，把与 claude 自身写盘撞车的窗口收到最小。
    """
    try:
        # 解析软链（macOS 上 /var -> /private/var、/tmp -> /private/tmp）：claude 内部
        # 按 realpath 比对 projects 键，若只写 abspath 键则软链工作目录仍会卡信任菜单。
        resolved = os.path.realpath(cwd)
        # 登记键的形态 MUST 与 claude 自己手点 "Yes" 时落的键一致：claude 在 Windows
        # 上以**正斜杠**路径登记 projects 键（2026-09-24 实测 2.1.263，手点 Yes 后
        # 落的是 ``C:/Users/...``），``os.path.realpath`` 给的是反斜杠——键对不上，
        # 预写的信任等于没写，新目录照样卡信任菜单。Linux/macOS 的 realpath 天然是
        # 正斜杠，不受影响。
        key = resolved.replace(os.sep, "/") if os.sep == "\\" else resolved
        path = _claude_config_path()
        data: dict = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                # 读不动就从空表起：只补 projects 这一枝，claude 下次启动会补齐其余。
                data = {}
        projects = data.get("projects")
        if not isinstance(projects, dict):
            projects = {}
        entry = projects.get(key)
        if not isinstance(entry, dict):
            entry = {}
        if entry.get("hasTrustDialogAccepted") is True:
            return  # 已信任：幂等，不写、不与运行中的 claude 抢盘
        entry["hasTrustDialogAccepted"] = True
        projects[key] = entry
        data["projects"] = projects
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(path))
    except Exception:  # 信任写入尽力而为，NEVER 让它把 launch 打死
        logger.warning("could not pre-trust workspace %r for claude", cwd, exc_info=True)


def _ensure_custom_api_key_approved(env: Mapping[str, str]) -> None:
    """起 TUI 前让 claude 别弹那张"Detected a custom API key"一次性确认屏。

    哪个环节出事、当事人看到什么：会话带着一把 claude 还没同意过的自定义密钥时，交互式
    TUI 先拦一屏确认框（``Do you want to use this API key?``，默认停在 ``No``），等一个
    按键。无人会话没人能按，就绪信号（空输入框）永不匹配这一屏，会话干等到 ``open()``
    超时、以 ``TmuxStartupError`` 收场，页面上只剩一句"never reached ready signal"——
    看不出是在等人按键（2026-10-14 WebUI 新建会话实测）。frago 起的会话一律带自定义
    端点，故任何用户**新绑一条连接、或换一把 key 之后第一次**都会中招，与平台无关。

    这道确认与前面两处（工作目录信任、危险模式确认）是同一类东西，处置也一样：把
    claude 自己那份登记幂等补上，让它别问。判据是 key 的**末尾 20 位**，记在
    ``~/.claude.json`` 的 ``customApiKeyResponses.approved``（用户手点 ``Yes`` 落的是
    同一个字段）。

    **还要把它从 ``rejected`` 里挪出来。** 谁在那只框上按了回车（默认停在 ``No``），
    claude 就把这把 key 记成拒绝，此后每次启动直接失败、报「未登录，请先 /login」，
    看不出跟密钥有关。用户绑这条连接、或指名用这条 profile 起会话，本身就是在选它。

    凭据从两处取：这一场会话将带的环境（``--use-profile`` 那条路经 tmux ``-e`` 注入，
    见 ``LaunchCtx.env``）与 claude 自己的设置文件（主角色那条路写在那里，会话环境里
    看不到）。两处都没有自定义密钥时什么都不做——订阅登录走的是另一套，那只框不出现。

    只补缺、不覆盖任何已有内容；已经是目标状态就一个字节都不写。写失败绝不阻断启动
    ——最坏回到现状（确认框照弹），而不是让一次登记写错把启动整个打死。
    """
    tails: list[str] = []
    for source in (env, _claude_settings_env()):
        for name in _CREDENTIAL_ENV_NAMES:
            value = source.get(name)
            if isinstance(value, str) and value:
                tail = value[-_API_KEY_APPROVAL_TAIL:]
                if tail not in tails:
                    tails.append(tail)
    if not tails:
        return
    try:
        path = _claude_config_path()
        data: dict = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                # 读不动就不写：这份文件里有用户的项目信任、引导状态，宁可让确认框
                # 照弹，也 NEVER 拿一份空表去顶替它。
                return
        responses = data.get("customApiKeyResponses")
        if not isinstance(responses, dict):
            responses = {}
        approved = [k for k in responses.get("approved", []) if isinstance(k, str)]
        rejected = [k for k in responses.get("rejected", []) if isinstance(k, str)]
        changed = False
        for tail in tails:
            if tail not in approved:
                approved.append(tail)
                changed = True
            if tail in rejected:
                rejected = [k for k in rejected if k != tail]
                changed = True
        if not changed:
            return
        responses["approved"] = approved
        responses["rejected"] = rejected
        data["customApiKeyResponses"] = responses
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(path))
    except Exception:  # noqa: BLE001 — 登记预写尽力而为，NEVER 让它把 launch 打死
        logger.warning("could not pre-approve claude custom api key", exc_info=True)


#: 会话级连接要经 ``--settings`` 递给 claude 的键前缀。
#:
#: 为什么非绕这一道不可：claude 启动时先把 ``~/.claude/settings.json`` 的 env 段套进
#: 它自己的进程环境，tmux ``new-session -e`` 注入的**同名键被盖回去**——2026-10-16
#: 隔离实验判死（进程环境指本地代理、用户设置指一个死端口，claude 走的是死端口）。
#: 改走 ``--settings`` 就压得过它（同一次实验换 ``--settings``，请求真的落到本地代理）。
#: 会话身份那几项（FRAGO_SESSION_ID / FRAGO_CONV_KEY）与 settings.json 不同名，
#: 照旧走会话环境，不必绕。
_PROFILE_ENV_KEYS = ("ANTHROPIC_",)


def _session_settings_path(session_id: str) -> Path:
    """这一场会话的 claude 设置文件落点（``~/.frago/agent-settings/<会话>.json``）。

    放家目录下的 frago 目录、不放系统临时目录：里面装的是这一场要用的连接密钥。
    每场一份、同名覆盖；跑完不删，同一场会话被重新拉起时正好复用。
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id))[:120] or "session"
    return Path.home() / ".frago" / "agent-settings" / f"{safe}.json"


def _session_settings_args(ctx: LaunchCtx) -> str:
    """把这一场的连接写进会话级设置文件，按 ``--settings <路径>`` 拼进启动命令。

    没有可覆盖的键（既没点名连接、也没绑 worker 连接）时返回空串，启动命令一字不变。
    写文件失败也返回空串——退回旧行为（这一场跑在用户全局那条连接上），好过一个附属
    文件把会话整个打死。

    **值走文件，命令行上只有路径**：启动命令是打进 pane 的 shell 里执行的，密钥写在
    命令行上会进 shell 历史、留在屏与记录里（同 ``LaunchCtx.env`` 那条注释的取舍）。
    """
    env = {
        k: v
        for k, v in dict(ctx.env or {}).items()
        if isinstance(v, str) and k.startswith(_PROFILE_ENV_KEYS)
    }
    if not env:
        return ""
    path = _session_settings_path(ctx.session_id)
    try:
        from frago.file_guard import atomic_write_text

        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            path,
            json.dumps({"env": env}, ensure_ascii=False),
            save_lkg=False,
        )
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    except OSError:
        logger.warning("会话级 claude 设置写不进去，这一场退回用户全局那条连接", exc_info=True)
        return ""
    return f" --settings {shlex.quote(str(path))}"


def _model_flag(ctx: LaunchCtx) -> str:
    """原生登录或显式覆盖时的 --model 启动参数。

    若会话环境已显式设置 ANTHROPIC_MODEL（自定义端点 Profile 通道），不重复追加
    --model，以免覆盖端点通道指定的模型名。
    """
    model = (ctx.model or "").strip()
    if not model:
        return ""
    if (ctx.env or {}).get("ANTHROPIC_MODEL"):
        return ""
    return f" --model {shlex.quote(model)}"


def _ensure_onboarding_completed() -> bool:
    """按放行裁决 D2 幂等补齐 ``~/.claude.json`` 的 ``hasCompletedOnboarding: true``。

    仅在 ``~/.claude.json`` 缺少 ``hasCompletedOnboarding`` 键时幂等补写 ``true``，
    严禁覆盖任何既有配置字段（含用户显式写入的 ``false``）；键已存在时零字节写入，
    文件损坏或写失败绝不阻断启动。
    """
    try:
        path = _claude_config_path()
        data: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return False
            if not isinstance(loaded, dict):
                return False
            data = loaded
        if "hasCompletedOnboarding" in data:
            return False
        data["hasCompletedOnboarding"] = True
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(path))
        return True
    except Exception:
        logger.warning("could not pre-seed claude hasCompletedOnboarding", exc_info=True)
        return False


def _prepare_env_and_flags(_ctx: LaunchCtx) -> dict[str, str]:
    """Tier A（放行裁决 D3）：会话级注入 DISABLE_AUTOUPDATER=1 从源头静音官方更新弹窗。"""
    return {"DISABLE_AUTOUPDATER": "1"}


def _prepare_config_seed(ctx: LaunchCtx) -> list[str]:
    """Tier B：启动前幂等补齐目录信任、危险模式跳过、自定义密钥同意与首次引导完成标记。"""
    before = _probe_readiness(ctx)
    before_pending = set(before.get("auto_prepare_actions") or ())

    _ensure_workspace_trusted(ctx.cwd)
    _ensure_dangerous_mode_prompt_skipped()
    _ensure_custom_api_key_approved(ctx.env)
    seeded_onboarding = _ensure_onboarding_completed()

    after = _probe_readiness(ctx)
    after_pending = set(after.get("auto_prepare_actions") or ())
    applied: list[str] = []
    for action_name in (
        "seed_claude_workspace_trust",
        "seed_claude_dangerous_mode_skip",
        "seed_claude_api_key_approval",
    ):
        if action_name in before_pending and action_name not in after_pending:
            applied.append(action_name)
    if seeded_onboarding:
        applied.append("seed_claude_onboarding")
    return applied


def _probe_readiness(ctx: LaunchCtx) -> dict[str, Any]:
    """100% 纯只读探测 Claude Code 启动前置就绪态（零磁盘写入、零网络请求）。"""
    located = find_claude_cli()
    installed = bool(located)

    cfg_data: dict[str, Any] = {}
    cfg_path = _claude_config_path()
    if cfg_path.exists():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg_data = loaded

    settings_data: dict[str, Any] = {}
    s_path = _claude_settings_path()
    if s_path.exists():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            loaded = json.loads(s_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                settings_data = loaded

    resolved = os.path.realpath(ctx.cwd) if ctx.cwd else ""
    key = resolved.replace(os.sep, "/") if os.sep == "\\" else resolved
    projects = cfg_data.get("projects") if isinstance(cfg_data.get("projects"), dict) else {}
    proj_entry = projects.get(key) if isinstance(projects, dict) else None
    ws_trusted = isinstance(proj_entry, dict) and proj_entry.get("hasTrustDialogAccepted") is True
    onboarding_key_present = "hasCompletedOnboarding" in cfg_data
    onboarding_done = cfg_data.get("hasCompletedOnboarding") is True
    onboarding_explicitly_disabled = onboarding_key_present and not onboarding_done
    dangerous_skipped = settings_data.get("skipDangerousModePermissionPrompt") is True

    tails: list[str] = []
    for source in (ctx.env or {}, _claude_settings_env()):
        for name in _CREDENTIAL_ENV_NAMES:
            val = source.get(name)
            if isinstance(val, str) and val:
                tail = val[-_API_KEY_APPROVAL_TAIL:]
                if tail not in tails:
                    tails.append(tail)
    responses = (
        cfg_data.get("customApiKeyResponses")
        if isinstance(cfg_data.get("customApiKeyResponses"), dict)
        else {}
    )
    approved = {k for k in (responses.get("approved") or []) if isinstance(k, str)}
    api_key_approved = all(t in approved for t in tails) if tails else True

    onboarding_prereq: dict[str, Any]
    if onboarding_done:
        onboarding_prereq = {
            "kind": "onboarding_completed",
            "satisfied": True,
            "tier": "idempotent_config_seed",
            "detail": "~/.claude.json 已标记 hasCompletedOnboarding",
        }
    elif onboarding_explicitly_disabled:
        onboarding_prereq = {
            "kind": "onboarding_completed",
            "satisfied": False,
            "tier": "fail_fast_human_required",
            "detail": "~/.claude.json 已显式配置 hasCompletedOnboarding 为非 true（严禁覆写，需人工确认）",
            "reason_code": "startup_onboarding_required",
        }
    else:
        onboarding_prereq = {
            "kind": "onboarding_completed",
            "satisfied": False,
            "tier": "idempotent_config_seed",
            "detail": "缺少 hasCompletedOnboarding（启动前自动幂等补缺）",
        }

    prerequisites: list[dict[str, Any]] = [
        {
            "kind": "binary_installed",
            "satisfied": installed,
            "tier": "fail_fast_human_required",
            "detail": "已检测到 claude CLI" if installed else "未检测到 claude CLI",
            **({} if installed else {"reason_code": "kernel_unavailable"}),
        },
        onboarding_prereq,
        {
            "kind": "workspace_trusted",
            "satisfied": ws_trusted,
            "tier": "idempotent_config_seed",
            "detail": (
                "当前目录已在 Claude 信任名单内"
                if ws_trusted
                else "当前目录尚未预写信任（启动前自动幂等补缺）"
            ),
        },
        {
            "kind": "permission_mode_bypassed",
            "satisfied": dangerous_skipped,
            "tier": "idempotent_config_seed",
            "detail": (
                "已开启 skipDangerousModePermissionPrompt"
                if dangerous_skipped
                else "尚未预写 skipDangerousModePermissionPrompt（启动前自动幂等补缺）"
            ),
        },
        {
            "kind": "update_modal_suppressed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "会话级注入 DISABLE_AUTOUPDATER=1 从源头静音更新弹窗",
        },
        {
            "kind": "api_key_approved",
            "satisfied": api_key_approved,
            "tier": "idempotent_config_seed",
            "detail": (
                "自定义密钥已登记或走官方订阅态"
                if api_key_approved
                else "自定义密钥待启动前幂等登记至 customApiKeyResponses.approved"
            ),
        },
    ]

    auto_actions: list[str] = []
    if not onboarding_key_present:
        auto_actions.append("seed_claude_onboarding")
    if not ws_trusted:
        auto_actions.append("seed_claude_workspace_trust")
    if not dangerous_skipped:
        auto_actions.append("seed_claude_dangerous_mode_skip")
    if not api_key_approved:
        auto_actions.append("seed_claude_api_key_approval")

    blocking_reasons: list[str] = []
    if not installed:
        status = "kernel_missing"
        blocking_reasons.append("kernel_unavailable")
    elif onboarding_explicitly_disabled:
        status = "blocked_human_action"
        blocking_reasons.append("startup_onboarding_required")
    elif auto_actions:
        status = "needs_auto_prepare"
    else:
        status = "ready"

    return {
        "kernel": "claude",
        "display_name": "Claude Code",
        "status": status,
        "installed": installed,
        "binary_path": located,
        "prerequisites": prerequisites,
        "blocking_reasons": blocking_reasons,
        "auto_prepare_actions": auto_actions,
        "telemetry_enabled": False,
    }


_CLAUDE_STARTUP_READINESS_SPEC = StartupReadinessSpec(
    probe_readiness=_probe_readiness,
    prepare_env_and_flags=_prepare_env_and_flags,
    prepare_config_seed=_prepare_config_seed,
    pre_ready_modal_handlers=(),
    startup_blocker_rules=(
        StartupBlockerRule(
            name="claude-session-missing",
            reason_code="startup_session_missing",
            pattern=r"no\s+conversation\s+found\s+with\s+session\s+id",
            streak_required=1,
            remediation_hint="原会话记录不存在，请新建会话继续。",
        ),
        StartupBlockerRule(
            name="claude-onboarding-screen",
            reason_code="startup_onboarding_required",
            pattern=r"Choose\s+the\s+text\s+style|Welcome\s+to\s+Claude\s+Code[\s\S]{0,200}(?:theme|color|style)",
            streak_required=2,
            remediation_hint="请先在终端运行一次 claude 完成首次引导设置后重试。",
        ),
        StartupBlockerRule(
            name="claude-workspace-trust",
            reason_code="startup_trust_required",
            pattern=r"Quick\s+safety\s+check|Yes,\s*I\s+trust\s+this\s+folder|Do\s+you\s+trust\s+the\s+files\s+in\s+this\s+folder",
            streak_required=2,
            remediation_hint="请确认该工作目录信任权限后重试。",
        ),
        StartupBlockerRule(
            name="claude-modal-blocked",
            reason_code="startup_modal_blocked",
            pattern=r"Bypass\s+Permissions\s+mode|Do\s+you\s+want\s+to\s+use\s+this\s+API\s+key",
            streak_required=2,
            remediation_hint="请查看 Claude Code 终端交互确认框后重试。",
        ),
        StartupBlockerRule(
            name="claude-quota-billing",
            reason_code="startup_quota_or_billing_blocked",
            pattern=r"credit\s+balance\s+is\s+too\s+low|quota\s+exceeded|insufficient\s+(?:credit|balance|quota)",
            streak_required=2,
            remediation_hint="请检查套餐额度或切换可用模型连接后重试。",
        ),
        StartupBlockerRule(
            name="claude-auth-wall",
            reason_code="startup_auth_required",
            pattern=(
                r"please\s+run\s*/?login|not\s+logged\s+in|invalid\s+api\s+key"
                r"|api\s+key[^\n]{0,40}(?:invalid|expired)|authentication\s+failed|sign\s+in\s+to\s+continue"
            ),
            streak_required=2,
            remediation_hint="请先完成 claude /login 登录或核查连接凭据后重试。",
        ),
    ),
)


def _launch(ctx: LaunchCtx) -> str:
    # 起会话前先把 cwd 标记为已信任，否则交互式 TUI 会卡在一次性 workspace-trust
    # 菜单、就绪信号永不出现、干等到超时（见 _ensure_workspace_trusted）。
    _ensure_workspace_trusted(ctx.cwd)
    # 同理，带 --dangerously-skip-permissions 起 TUI 会在没确认过危险模式的机器上
    # 卡一屏警告菜单，症状与上面一模一样（见 _ensure_dangerous_mode_prompt_skipped）。
    _ensure_dangerous_mode_prompt_skipped()
    # 同理，这一场带着一把 claude 还没同意过的自定义密钥时，TUI 会先拦一屏
    # 「Detected a custom API key」确认框（见 _ensure_custom_api_key_approved）。
    _ensure_custom_api_key_approved(ctx.env)
    # D2：全新 HOME 补齐 hasCompletedOnboarding 避免首次欢迎/主题引导屏阻断就绪。
    _ensure_onboarding_completed()
    # tmux 后端下 claude 在非交互注入场景需要免去逐次权限确认，否则首条 prompt
    # 会卡在权限弹窗、就绪信号永不出现。LaunchCtx 目前没有可表达跳权限的字段，
    # 直接拼入该 flag。
    #
    # 这一场若换了连接，连接的值经 ``--settings`` 带上（见 _session_settings_args）——
    # 只写进 tmux 会话环境的话，用户 settings.json 的 env 段会把它们盖回去。
    head = "claude --dangerously-skip-permissions" + _session_settings_args(ctx) + _model_flag(ctx)
    # 生产冷启动恢复 Claude Code 必须强制携带 `--` 分隔符，防止以 `-` 开头的首句被解析为非法选项
    prompt_part = (
        f" -- {shlex.quote(ctx.initial_prompt)}"
        if ctx.initial_prompt is not None
        else ""
    )
    sid = ctx.session_id if ctx.native_session_id else claude_session_uuid(ctx.session_id)
    if tc_mod.locate_transcript(sid, cwd=ctx.cwd) is not None:
        return f"{head} --resume {sid}{prompt_part}"
    if ctx.require_existing_session:
        raise TmuxSendError(
            ctx.session_id,
            "原会话记录已不存在或无法读取，请新建任务继续。",
            error_kind="session_record_missing",
        )
    return f"{head} --session-id {sid}{prompt_part}"


def _verify_resume_target_exists(ctx: LaunchCtx) -> bool:
    sid = ctx.session_id if ctx.native_session_id else claude_session_uuid(ctx.session_id)
    return tc_mod.locate_transcript(sid, cwd=ctx.cwd) is not None


def _cold_start_baseline(session: TmuxAgentSession) -> int | None:
    path = transcript_path_for(session)
    return _transcript_size(path)


def _cold_start_advanced(
    _session: TmuxAgentSession, baseline: int | None, current: int | None
) -> bool:
    if baseline is None:
        return isinstance(current, int) and current > 0
    return isinstance(current, int) and current > baseline


CLAUDE_COLD_START_CONFIRM_WINDOW_S: float = 25.0

_CLAUDE_COLD_START_SPEC = ColdStartSpec(
    confirm_window_s=CLAUDE_COLD_START_CONFIRM_WINDOW_S,
    supports_resume_delivery=True,
    supports_new_session_delivery=False,
    verify_resume_target_exists=_verify_resume_target_exists,
    transcript_baseline=_cold_start_baseline,
    has_transcript_advanced=_cold_start_advanced,
    missing_session_patterns=(r"No conversation found with session ID:",),
    unsupported_flag_patterns=(r"error:\s*unknown option",),
    startup_block_patterns=(
        r"Quick safety check",
        r"Yes,\s*I trust this folder",
        r"Do you want to use this API key",
        r"Bypass Permissions mode",
        r"invalid\s+api\s+key",
        r"api\s+key[^\n]{0,40}(?:invalid|expired)",
        r"please\s+run\s*/login",
        r"not\s+logged\s+in",
        r"authentication\s+failed",
        r"sign\s+in\s+to\s+continue",
    ),
)


def transcript_path_for(session: TmuxAgentSession) -> Path | None:
    """定位该会话的 claude transcript jsonl（探针 / 真空闲判定 / 持续转发器共用）。

    与 ``_launch`` 同一套规则：native 会话原样用真实 id 定位，否则按 uuid5 派生。
    解析核心已在 session/，顶层 eager 导入。
    """
    sid = session_id_for(session.session_id, native=session.native_session_id)
    return tc_mod.locate_transcript(sid, cwd=session.cwd)


def is_truly_idle(
    session: TmuxAgentSession,
    *,
    silence_s: float = 3.0,
    now: float | None = None,
) -> bool:
    """真空闲判定（spec 20260627 Phase 6）：四个结构信号缺一不可。

    真空闲 = ① ready 空输入框出现 + ② 无 spinner/工作转轮 + ③ pane 无 "shell(s)
    still running" + ④ transcript 文件 mtime 已静默 ``silence_s`` 秒。任一不满足
    都视为「仍在干活」（可能后台 worker / 异步续干在跑）：此时 NEVER 喂下一条、
    NEVER 回收会话，否则会插话打断、甚至杀掉后台 worker 丢结果。

    全用结构信号、NEVER 语义判断。``now`` 可注入便于单测；transcript 定位不到时
    跳过 mtime 这一信号（无锚点不阻塞前三信号已成立的空闲判定）。
    """
    pane = session.capture_pane()
    if not _READY_BOX.matches(pane):
        return False
    if _BUSY.search(pane) is not None or _WORKING.matches(pane):
        return False
    if _SHELL_RUNNING.search(pane) is not None:
        return False
    path = transcript_path_for(session)
    if path is not None:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return True
        clock = time.time() if now is None else now
        if clock - mtime < silence_s:
            return False
    return True


def is_terminal_busy(pane: str) -> bool:
    """claude 专属终端忙碌探针契约：匹配后台 shell、括号耗时/token/interrupt 与工作转轮。"""
    if not pane:
        return False
    if _SHELL_RUNNING.search(pane) is not None:
        return True
    if _BUSY.search(pane) is not None:
        return True
    return _WORKING.matches(pane)


_TURN_ERROR_NOTE = "claude 本轮执行返回错误，未产出有效答复。"
_EMPTY_ANSWER_NOTE = (
    "claude 本轮结束但没有任何文本输出，可能是上游接口异常、鉴权失败或空答中断。"
)


def _completion_probe(session: TmuxAgentSession) -> CompletionVerdict | None:
    """权威完成探针：读 claude 的 session JSONL 判本轮是否答完 + 取最终文本。

    定位不到 transcript（jsonl 尚未生成 / 路径未知）时返回 None，由 driver 当帧
    退回 pane 防抖——保证无 transcript 场景与原读屏行为一致。解析核心在 session/，
    顶层 eager 导入。
    """
    path = transcript_path_for(session)
    if path is None:
        return None
    completion = tc_mod.evaluate_file(path)
    marker = completion.last_uuid or completion.request_id
    if marker is None and (completion.done or completion.is_error):
        if completion.last_terminal_ts is not None:
            marker = f"ts:{completion.last_terminal_ts.isoformat()}"
        else:
            size = 0
            with contextlib.suppress(OSError):
                size = path.stat().st_size
            digest = hashlib.sha1(
                f"{completion.stop_reason or ''}\0{completion.error_message or ''}\0{completion.final_text}".encode(
                    "utf-8", errors="replace"
                )
            ).hexdigest()[:12]
            marker = f"synth:{size}:{digest}"
    if completion.is_error and not completion.empty_answer:
        err_text = (completion.error_message or "").strip() or _TURN_ERROR_NOTE
        logger.warning(
            "claude turn finished with error (session=%s, marker=%s): %s",
            session.session_id,
            marker,
            err_text,
        )
        from frago.agent_driver.startup_readiness import classify_turn_error_verdict

        v_status, v_reason = classify_turn_error_verdict("claude", err_text)
        return CompletionVerdict(
            done=True,
            text=err_text,
            marker=marker,
            status=v_status,
            reason_code=v_reason,
        )
    if not completion.done:
        return CompletionVerdict(
            done=False,
            text=None,
            marker=completion.last_uuid,
        )
    if completion.empty_answer or not completion.final_text.strip():
        pane_now = ""
        capture = getattr(session, "capture_pane", None)
        if callable(capture):
            with contextlib.suppress(Exception):
                pane_now = capture() or ""
        if pane_now and _NEEDS_INPUT.matches(pane_now):
            return CompletionVerdict(
                done=True,
                text=_EMPTY_ANSWER_NOTE,
                marker=marker,
                status="needs_input",
            )
        logger.warning(
            "claude turn finished with empty output (session=%s, marker=%s)",
            session.session_id,
            marker,
        )
        return CompletionVerdict(
            done=True,
            text=(completion.error_message or "").strip() or _EMPTY_ANSWER_NOTE,
            marker=marker,
            status="error",
        )
    return CompletionVerdict(
        done=True,
        text=completion.final_text,
        marker=marker,
    )


def _submitted(pane: str) -> bool:
    """Enter 确已生效的结构信号：输入框回空 或 忙碌标记出现，任一即真。"""
    return _READY_BOX.matches(pane) or _BUSY.search(pane) is not None


# 清残留探针：C-u 清缓冲区后 TUI 懒重绘（pane 仍显示旧文本，直到下一个按键才
# 刷新），读屏等空框验证不了"确已清空"。故敲一个探针字符强制重绘：输入框只剩
# ``❯ x``（❯ 后是 nbsp \xa0——claude 输入框的渲染特征，shell 提示符/回显是普通
# 空格，恰好排除"shell 阶段误判已清"）即证明缓冲区里只有探针，再退格删掉探针，
# 缓冲区即空。显示层可能又留旧文本的 ghost，无妨：后续 submit 逐键输入会重绘，
# 提交验证走 transcript 权威信号，不依赖读屏。
_CLEAR_PROBE_CHAR = "x"
_CLEAR_PROBE_ONLY = re.compile(rf"(?m)^\s*│?\s*[>❯]\xa0{_CLEAR_PROBE_CHAR}\s*$")
_CLEAR_RETRIES = 3
_CLEAR_PROBE_POLLS = 10


def _clear_input(session: TmuxAgentSession) -> bool:
    """清空输入框残留并结构化确认。返回 True = 缓冲区确已清空。"""
    for _ in range(_CLEAR_RETRIES):
        session.send_keys("C-u")
        session.send_text(_CLEAR_PROBE_CHAR)
        for _ in range(_CLEAR_PROBE_POLLS):
            if _CLEAR_PROBE_ONLY.search(session.capture_pane()):
                session.send_keys("BSpace")
                return True
            session._sleep(session._poll_interval_s)
        # 探针没有独占输入框（C-u 未生效 / shell 阶段），退掉探针字符再试或放弃。
        session.send_keys("BSpace")
    return False


def _transcript_size(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


def _tui_is_gone(session: TmuxAgentSession) -> bool:
    """claude 已经确定不在了吗——只认**屏上写着的启动失败**，读不到屏一律当"还在"。

    单向判据：反过来拿"就绪信号没命中"判死，会在重绘中途的空窗帧误伤健康会话。
    """
    try:
        return _FATAL_STARTUP.search(session.capture_pane()) is not None
    except Exception:  # noqa: BLE001 — 读不到屏不是"它死了"
        return False


def _submit(session: TmuxAgentSession, prompt: str) -> None:
    """投喂一轮。**按 Enter 之前先确认 claude 还在——这一条是安全闸。**

    claude 起不来时（``No conversation found`` / ``Session ID … is already in use``）
    会打印一句就退出，pane 落回 shell 提示符。而裸 ``❯ `` 提示符与 claude 自己的空输入
    框在读屏上长得一模一样（``_READY_BOX`` 两者都命中，20260902 实测），所以就绪判据
    在某些提示符主题下拦不住这一屏。拦不住就意味着：用户在页面上打的那句话被送进
    shell 并按下 Enter，**当成命令执行**。

    不按 Enter 的话，文本只停在 shell 的行缓冲里不会执行，本轮交给完成轮询的
    needs_input 门去收（那道门认同一批字样）。
    """
    session.send_text(prompt)
    # claude TUI 的粘贴检测把紧随粘贴突发到达的 Enter 当成粘贴内容里的换行而非
    # 提交，长消息会整段滞留输入框（PA 卡死的根因）。停 2 秒让突发先结束。
    session._sleep(_PASTE_SETTLE_S)
    # 静置后仍偶发被吞：发 Enter 后轮询验证提交生效，滞留则重发 Enter 再验，
    # 重试上限 _ENTER_RETRIES 次。验证优先采信 transcript 增长（权威），无
    # transcript 才退回 pane 启发式——理由见 _SUBMIT_VERIFY_POLLS 注释。
    path = transcript_path_for(session)
    baseline_size = _transcript_size(path)
    confirmed = False
    for attempt in range(1 + _ENTER_RETRIES):
        if _tui_is_gone(session):
            logger.warning(
                "claude 在提交前就已经起不来了，不按 Enter（session=%s）——"
                "按下去等于把用户那句话交给 shell 执行",
                session.session_id,
            )
            return
        session.send_keys("Enter")
        confirmed = False
        for _ in range(_SUBMIT_VERIFY_POLLS):
            if baseline_size is not None:
                size = _transcript_size(path)
                confirmed = size is not None and size > baseline_size
            else:
                confirmed = _submitted(session.capture_pane())
            if confirmed:
                break
            session._sleep(session._poll_interval_s)
        if confirmed:
            break
        if attempt < _ENTER_RETRIES:
            session._sleep(min(0.5 * (2**attempt), 2.0))
    if not confirmed and baseline_size is not None:
        tail = ""
        with contextlib.suppress(Exception):
            tail = session.capture_pane()[-400:]
        with contextlib.suppress(Exception):
            _clear_input(session)
        attempts = 1 + _ENTER_RETRIES
        logger.warning(
            "claude submit unconfirmed after %d enters (session=%s, baseline_size=%s)",
            attempts,
            session.session_id,
            baseline_size,
        )
        raise TmuxSendError(
            session.session_id,
            f"claude 消息投喂未落地：已尝试 {attempts} 次回车，会话记录仍未增长（baseline={baseline_size}），已清理输入框",
            tmux_name=getattr(session, "tmux_name", ""),
            attempts=attempts,
            tail=tail,
            error_kind="submit_unconfirmed",
        )
    # 确认已进入忙碌态再交还 driver 轮询完成，否则首帧落在提交后空窗里会误判完成。
    # 命中即返回；始终未命中（瞬时回复 / fake runner）则跨过 N 轮后放行。
    for _ in range(_BUSY_CONFIRM_POLLS):
        if _BUSY.search(session.capture_pane()) is not None:
            return
        session._sleep(session._poll_interval_s)


# 首启横幅误提取：agent start 刚返回就 send 时，pane 里 shell 回显的启动命令行
# （``❯ claude --dangerously-skip-permissions …``）会被当成答案文本带出。该行是
# 命令回显、NEVER 是答案，提取时整行剔除。_read_answer 路径里它以 ``❯`` 起头、
# 命中 _BLOCK_END 天然截断，这里只需管 _extract 的通用 delta 路径。
_LAUNCH_ECHO = re.compile(r"claude\s+--dangerously-skip-permissions")


def _extract(delta: str) -> str:
    lines = [
        ln
        for ln in delta.splitlines()
        if not _CHROME_LINE.match(ln) and not _LAUNCH_ECHO.search(ln)
    ]
    return "\n".join(ln.strip() for ln in lines).strip()


# 提示符回显行（``❯ <prompt>`` / ``> <prompt>``，❯ 后可能是 nbsp）。
_ECHO = re.compile(r"^\s*[>❯][\s ]+(?P<text>\S.*)$")
# 一轮答案与下一轮之间的边界：分隔线 / 空输入框 / 下一条提示符回显。
_BLOCK_END = re.compile(r"^\s*(?:─{5,}|[>❯])")
# claude 答案块的起始 bullet。
_ANSWER_BULLET = re.compile(r"^\s*⏺\s?")


def _read_answer(pane: str, prompt: str) -> str:
    """从完成时可见 pane 抽取"本轮 prompt"对应的答案。

    claude 把每轮答案以 ``⏺`` bullet 渲染在该轮提示符回显（``❯ <prompt>``）下方、
    底部输入框上方。多轮常驻会话里上轮内容仍可见，故按 prompt 回显定位本轮区块，
    取其后、下一边界前的 bullet 文本——保证 delta 语义（只返回本轮新答案）。

    当超长/多行 prompt 滚出可见区导致回显锚点失配（``start == -1``）时，严禁回退
    到抓取整屏文本（否则会把未消化的提示词残片伪装成答复）：此时仅在屏幕中存在
    明确的 ``⏺`` 答案起始标记时截取最后一个答案块；屏幕无 ``⏺`` 时诚实返回空串。
    """
    norm = prompt.replace(" ", " ").strip()
    lines = pane.splitlines()
    # 自底向上找最后一次本轮 prompt 的回显行（多轮时锁定最新一轮）。
    start = -1
    for i in range(len(lines) - 1, -1, -1):
        m = _ECHO.match(lines[i])
        if m and m.group("text").replace(" ", " ").strip() == norm:
            start = i
            break
    if start >= 0:
        block = lines[start + 1 :]
    else:
        # 锚点失配：仅承认显式 ⏺ 答案块，绝不把无 bullet 的提示词/终端残片当答复。
        last_bullet = -1
        for i in range(len(lines) - 1, -1, -1):
            if _ANSWER_BULLET.match(lines[i]):
                last_bullet = i
                break
        if last_bullet < 0:
            return ""
        # 向上回溯至最近一个区块边界，再从该区块内的第一个 ⏺ 开始截取。
        seg_start = 0
        for i in range(last_bullet - 1, -1, -1):
            if _BLOCK_END.match(lines[i]):
                seg_start = i + 1
                break
        first_bullet = last_bullet
        for i in range(seg_start, last_bullet + 1):
            if _ANSWER_BULLET.match(lines[i]):
                first_bullet = i
                break
        block = lines[first_bullet:]
    out: list[str] = []
    for ln in block:
        if _BLOCK_END.match(ln):
            break
        if _CHROME_LINE.match(ln):
            continue
        stripped = _ANSWER_BULLET.sub("", ln).strip()
        if stripped:
            out.append(stripped)
    return "\n".join(out).strip()


def _profile_env(profile: APIProfile) -> dict[str, str]:
    """把一条 profile 翻成 claude 的 ``ANTHROPIC_*`` 环境变量。

    复用 init/WebUI 同一套翻译逻辑（``build_claude_env_config``），保证 tmux 会话与
    激活 profile 写进 settings.json 的字段完全一致；认证头的选择由该函数内部走
    ``configurator.resolve_auth_style`` 这个公共出口——密钥与自定义 URL 都已作为参数
    交给它，自定义端点因此能用上按密钥前缀 / 主机名的结构化推断。tmux ``-e`` 要求值
    为字符串，故统一 str() 化（顺带把 API_TIMEOUT_MS 等 int 值转为字符串）。
    """
    from frago.init.configurator import build_claude_env_config

    env = build_claude_env_config(
        endpoint_type=profile.endpoint_type,
        api_key=profile.api_key,
        custom_url=profile.url if profile.endpoint_type == "custom" else None,
        default_model=profile.default_model,
        sonnet_model=profile.sonnet_model,
        haiku_model=profile.haiku_model,
        context_window=profile.context_window,
    )
    return {k: str(v) for k, v in env.items()}


def _profile_apply(profile: APIProfile) -> None:
    """激活到 claude：把这条 profile 写进 ``~/.claude/settings.json`` 的 env 区。

    与 ``_profile_env`` 同源同字段，区别只是落点——那边注进一个 tmux 会话，这边写进
    claude 下次启动就会读的配置。写的是**合并**（``save_claude_settings`` 只更新 env
    里的同名键），用户自己加的其它设置一个不动。

    ``ensure_claude_json_for_custom_auth`` 是配套动作：不补 ``~/.claude.json`` 的最小
    字段，claude 会当成没登录过、把人拦在官方登录流程里，配好的端点一次都用不上。
    """
    from frago.init.configurator import (
        build_claude_env_config,
        ensure_claude_json_for_custom_auth,
        save_claude_settings,
    )

    env_config = build_claude_env_config(
        endpoint_type=profile.endpoint_type,
        api_key=profile.api_key,
        custom_url=profile.url if profile.endpoint_type == "custom" else None,
        default_model=profile.default_model,
        sonnet_model=profile.sonnet_model,
        haiku_model=profile.haiku_model,
        context_window=profile.context_window,
    )
    ensure_claude_json_for_custom_auth()
    save_claude_settings({"env": env_config})


def _profile_revert() -> None:
    """取消激活：把 ``ANTHROPIC_*`` 那组键从 settings.json 里摘掉，退回官方登录。

    只摘 frago 认识的那几个键，用户自己写在 env 里的其它变量保留。
    """
    from frago.init.configurator import clear_api_env_from_settings

    clear_api_env_from_settings()


_CLAUDE_NATIVE_MODELS: tuple[tuple[str, str], ...] = (
    ("opus", "Opus (alias)"),
    ("sonnet", "Sonnet (alias)"),
    ("haiku", "Haiku (alias)"),
    ("opus[1m]", "Opus 1M (alias)"),
    ("sonnet[1m]", "Sonnet 1M (alias)"),
)


def _native_model_apply(model: str | None) -> None:
    """原生登录态下仅原子更新 ``~/.claude/settings.json`` 顶层 ``model`` 键。

    严禁触碰 ``env`` / ``hooks`` / ``permissions`` 等其余键。
    """
    path = _claude_settings_path()
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("claude settings at %s is unreadable; leaving it alone", path)
            return
        if not isinstance(loaded, dict):
            logger.warning("claude settings at %s is not a JSON object; leaving it alone", path)
            return
        data = loaded
    cleaned = (model or "").strip()
    if cleaned:
        data["model"] = cleaned
    else:
        data.pop("model", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _read_native_model() -> str | None:
    """只读探测 ``~/.claude/settings.json`` 顶层 ``model`` 值。"""
    path = _claude_settings_path()
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    raw = loaded.get("model")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _list_native_models() -> list[dict[str, str]]:
    """返回 Claude Code 原生登录常用模型别名候选。"""
    return [{"id": mid, "label": label} for mid, label in _CLAUDE_NATIVE_MODELS]


CLAUDE_DRIVER = AgentDriver(
        agent_type="claude",
        launch_command=_launch,
        display_name="Claude Code",
        # claude 多半是 npm 全局装的，可能躺在 nvm/fnm/volta/asdf/pnpm 各自的目录里，
        # 而 server 进程的 PATH 未必包含它们——探测复用 compat 里那份深挖，NEVER 在这
        # 里退化成一句 which。
        locate=find_claude_cli,
        accepts_session_id=True,
        ready_signal=_READY,
        ready_signal_ansi=True,
        submit=_submit,
        done_signal=_DONE,
        extract=_extract,
        read_answer=_read_answer,
        completion_probe=_completion_probe,
        needs_input_signal=_NEEDS_INPUT,
        exception_handlers=[],
        # claude v2.1.x：Escape 不清输入框（20260717 live 实测无效），C-u 清行 +
        # 探针强制重绘确认（懒重绘 TUI 读屏验证不可靠，见 _clear_input）。
        clear_input=_clear_input,
        # attached 流式（Phase 6）据此 tail 本会话 jsonl；定位规则与 completion_probe
        # / is_truly_idle 共用同一个 ``transcript_path_for``，NEVER 各自派生一份。
        # 字节偏移的增量读取逻辑在 JsonlTranscriptSource 里，driver 只负责给路径。
        transcript_source=lambda s: JsonlTranscriptSource(
            "claude", lambda: transcript_path_for(s)
        ),
        # profile → ANTHROPIC_*（spec 20260725 Phase 4）。claude 的权限放行靠启动开关，
        # Tier A 更新弹窗静音（DISABLE_AUTOUPDATER=1）收敛于 startup_readiness 切面，
        # 保持 session_env=None 100% 向后兼容。
        profile_env=_profile_env,
        # 激活 → 写进 ~/.claude/settings.json，人自己起的 claude 也跟着走。
        profile_apply=_profile_apply,
        profile_revert=_profile_revert,
        native_model_apply=_native_model_apply,
        list_native_models=_list_native_models,
        read_native_model=_read_native_model,
        # 显式挂载待输入探针、忙碌探针、Profile 激活与冷启动直传契约
        awaiting_input=awaiting_input,
        is_busy=is_terminal_busy,
        profile_mode="file_and_env",
        cold_start_spec=_CLAUDE_COLD_START_SPEC,
        startup_readiness=_CLAUDE_STARTUP_READINESS_SPEC,
    )

register_driver(CLAUDE_DRIVER)
