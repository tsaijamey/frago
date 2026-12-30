"""codex (OpenAI Codex CLI) TUI driver。

屏幕信号与启动行为全部来自 codex-cli 0.147.0 上的真实 pane 实测。

这一版换掉了首版占位实现。占位版的就绪信号是 ``(?i)codex|>\\s``，而 tmux 起会话
的第一步就是往 shell 里敲 ``codex`` 这行启动命令——命令回显自己就命中了就绪信号。
于是提示词在 TUI 还没起来时被投进 shell，永远到不了 codex；本轮既没有答案也没有
报错，一路空等到超时。现场证据：pane 上提示词躺在 zsh 提示符那一行，codex 的输入
框干干净净，``frago agent`` 挂满两分钟。这类静默挂起是本 driver 首要要防的东西。

## 启动路上的三道门

交互式 codex 在真正可用之前会依次弹三个模态，任何一个没处理都会让就绪信号永不
出现、会话干等到超时：

1. **有新版本**——``✨ Update available!`` 三选一菜单。用 ``-c
   check_for_update_on_startup=false`` 从源头关掉，而不是起来之后抢着敲 Esc：
   ``open()`` 的异常处理器是**等到就绪之后**才跑的，而这个模态恰恰挡在就绪前面，
   靠它救不了场。
2. **目录未信任**——``Do you trust the contents of this directory?``。信任记录在
   ``config.toml`` 的 ``[projects."<路径>"] trust_level``，且**只认落盘的配置**：
   实测 ``-c 'projects."<路径>".trust_level="trusted"'` 这样的命令行覆盖不起作用，
   所以起会话前得把它幂等地写进配置（``_ensure_workspace_trusted``），与 claude
   那边预写 ``~/.claude.json`` 是同一手法。
3. **钩子待复核**——``Hooks need review``。frago 自己装的钩子自己认，
   ``--dangerously-bypass-hook-trust`` 正是给"已在外部核过钩子来源的自动化"准备的
   开关。真人自己开 codex 时这道门照常在，frago 一个字都不改。

## 判完成靠记录不靠读屏

codex 把整个会话写成一个 append-only 的 rollout JSONL，一轮的收尾是一条
``task_complete``（带 ``turn_id`` 与 ``last_agent_message``）。这是权威判据，
``_completion_probe`` 走它；读屏只在会话 id 还没认领时兜底。会话 id 是认领来的
（codex 只接受 ``codex resume <id>`` 续接，不接受"用我给的 id 新建"），但比
opencode 好办：codex 的会话文件在 TUI 起来那一刻就建好，不必等首轮提交。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import shutil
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
from frago.agent_driver.tmux_session import TmuxAgentSession, TmuxSendError, _pane_tail
from frago.agent_driver.transcript_source import JsonlTranscriptSource
from frago.compat import find_agent_cli
from frago.session import codex_store

if TYPE_CHECKING:
    from collections.abc import MutableMapping

logger = logging.getLogger(__name__)

# 起会话时恒定携带的开关。三个各有出处，见模块头。
#
# ``--dangerously-bypass-approvals-and-sandbox`` 与 claude driver 的
# ``--dangerously-skip-permissions`` 是同一个决定：frago 驱动的是无人值守会话，
# 留着审批门就等于让第一次写文件卡住整轮。真人自己敲 codex 时这些开关一个都不在。
_BASE_FLAGS = (
    "-c check_for_update_on_startup=false "
    "-c notice.hide_full_access_warning=true "
    "-c notice.hide_rate_limit_model_nudge=true "
    "--dangerously-bypass-hook-trust "
    "--dangerously-bypass-approvals-and-sandbox"
)

# 就绪：两个结构信号任一命中。
#   ① 启动横幅框里的 ``>_ OpenAI Codex (v…)``——全新会话与 ``resume`` 回放后都在；
#   ② 输入框下方的状态页脚 ``<模型> <档位> · <工作目录>``——横幅被长历史顶出可见区
#      时由它接手。
# 两者 MUST 都不命中 shell 里那行启动命令的回显，否则又会退回到"TUI 还没起来就投喂"
# 的静默挂起。页脚要求 ``·`` 两侧是空白且其后紧跟路径起始字符，这样不会误命中
# 用户 shell 提示符里成串的 ``···`` 分隔线（那种 ``·`` 之间没有空格）。
# 两条式子都不带内联 ``(?m)``：``PaneMatcher`` 编译时已经给了 ``re.MULTILINE``，
# 而把两条各自带 ``(?m)`` 的式子用 ``|`` 拼起来会让第二个全局标志落在表达式中间，
# Python 3.11+ 直接抛 PatternError——整个 driver 连装载都装载不了。
_BANNER_PAT = r"^\s*│\s*>_\s*OpenAI\s+Codex\b"
_FOOTER_PAT = r"^[^\n│╭╰]*\S\s·\s+[~/][^\n]*$"
_READY_SIGNAL = PaneMatcher(name="codex-ready-signal", pattern=rf"{_BANNER_PAT}|{_FOOTER_PAT}")

# 启动期的致命失败。**横幅在，不等于会话活着。**
#
# 现场是这样的：codex 0.149 给每场会话上了单写者锁，同一个会话第二次
# ``codex resume <id>`` 会在 TUI bootstrap 阶段失败——
#
#     Resuming session…
#     › Error: Failed to resume session from …/rollout-….jsonl: thread/resume failed
#       during TUI bootstrap: thread <id> already has an active writer (code -32600)
#
# 而这一屏上**启动横幅是在的**（它先画横幅、再回放会话、才失败），于是就绪信号当场命中、
# ``open()`` 认为起好了。紧接着 codex 自己退出、pane 落回 shell 提示符，而 frago 把用户
# 那句话打进了 shell——话被当成命令执行，完成信号永不出现，本轮一路空等到超时。也就是本
# driver 模块头列为首要要防的那种静默挂起，只是这一次它披着"已就绪"的皮。
#
# 撞得上这一屏的不止一种情形：人自己在终端里开着同一场 codex、服务重启后遗留的孤儿 tmux
# 还占着写者、页面同时从两处续接同一场。共同点是**这一屏永远不该被当成就绪**。
#
# 判据只认带明确失败语义的组合，NEVER 只匹配裸 ``Error``——正常答案正文里就会出现这个词。
#
# 单写者锁在屏上的措辞有两代，两代都要认。0.149 报的是 ``already has an active writer``；
# 新版把它换成了人话 ``This conversation is open in another app``（20261009 实测，同一屏
# 上还写着 ``Close it there and press R to continue here``）。只认老措辞的话，撞上新版的
# 这一场会被当成就绪——页脚在、横幅在、错误行认不出来——提示词被打进那个模态，本轮一路
# 空等到超时；用户看到的是"发不出去"且没有任何原因。
_LOCK_SCREEN = (
    r"failed\s+to\s+resume\s+session"
    r"|already\s+has\s+an\s+active\s+writer"
    r"|resume\s+failed\s+during\s+TUI\s+bootstrap"
    r"|this\s+conversation\s+is\s+open\s+in\s+another\s+app"
)
_FATAL_STARTUP = re.compile(rf"(?i){_LOCK_SCREEN}")
# codex-cli 0.155.1 启动后 ~1.2s 先渲染含 ``model: loading`` 的过渡横幅（此时无页脚），
# 约 2.8s 才切入登录菜单或真正就绪态。若无稳定页脚，绝不能在该过渡帧上抢跑判就绪。
_MODEL_LOADING = re.compile(
    r"(?mi)^\s*│?\s*model:\s+loading(?:\s+/model\b|\s*│|\s*$)"
)


class _CodexReady:
    """就绪 = 结构信号在 **且** 屏上没有致命的启动失败 **且** 不停留在 ``model: loading`` 过渡帧。

    多加的那半句判据是全部要点：只看结构信号的话，一屏"横幅在、会话已经起不来"或
    ``codex 0.155.1`` 的 ``model: loading`` 过渡帧会被判成就绪；若底部已出现真实状态页脚
    ``<model> · <dir>``（极少数版本顶栏不重绘的场景），则放行不误拦。
    """

    name = "codex-ready"

    def matches(self, text: str) -> bool:
        if _FATAL_STARTUP.search(text) is not None:
            return False
        if _MODEL_LOADING.search(text) is not None:
            return _DONE_FOOTER.matches(text)
        return _READY_SIGNAL.matches(text)


_READY = _CodexReady()

# 忙碌：codex 干活时在页脚给中断提示。判完成走 rollout 权威探针，这里服务于
# 探针不可用时的读屏退路以及驱动级 busy_probe / awaiting_input_probe。
_BUSY = re.compile(r"(?i)esc\s+to\s+(?:interrupt|cancel)|Esc\s+again\s+to\s+interrupt")
_SPINNER_RE = re.compile(r"(?m)^\s*[✻✽✶✢✳✺✷✸✹✦·*∗•◦⠋⠙⠹⠸⠼⠴⠦⠧][^\n]*…")
_ANSI_RE = re.compile(
    r"\x1b\[([0-9;:?]*)([A-Za-z])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]"
)
_PROMPT_LINE_RE = re.compile(r"(?m)^\s*›(?:\s+Ask\s+Codex\s+to\s+do\s+anything\s*|\s*)$")


def strip_ansi(ansi: str) -> str:
    """剥离带颜色屏面的 ANSI 转义序列，还原纯文本。"""
    return _ANSI_RE.sub("", ansi or "")


def _codex_control_tail(plain: str) -> str:
    """截取 Codex 窗格底部活跃控制区（最后 10 行非空行），规避历史输出残留字样误判。"""
    lines = [ln for ln in (plain or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    return "\n".join(lines[-10:])


def is_terminal_busy(pane: str) -> bool:
    """Codex 专属终端忙碌探针契约：仅检查底部活跃控制区是否含中断提示或工作转轮。"""
    if not pane:
        return False
    plain = strip_ansi(pane)
    tail = _codex_control_tail(plain)
    if not tail:
        return False
    if _BUSY.search(tail) is not None:
        return True
    return _SPINNER_RE.search(tail) is not None


def awaiting_input(pane_ansi: str) -> bool:
    """这场 Codex CLI 会话是否停在待输入态、等人说下一句。

    判据：
    1. 底部控制区无忙碌标记（``esc to interrupt`` / 转轮）；
    2. 屏面无单写者锁等致命启动错误（``_FATAL_STARTUP``）与认证墙（``_NEEDS_INPUT``）；
    3. 非启动命令回显，且命中就绪结构信号（横幅 / 状态页脚 / 空闲提示符 ``›``）。
    """
    if not pane_ansi:
        return False
    plain = strip_ansi(pane_ansi)
    if not plain.strip():
        return False
    if is_terminal_busy(plain):
        return False
    if _FATAL_STARTUP.search(plain) is not None:
        return False
    if _NEEDS_INPUT.matches(plain):
        return False
    if _MODEL_LOADING.search(plain) is not None and not _DONE_FOOTER.matches(plain):
        return False
    if re.search(r"codex\s+-c\s+check_for_update_on_startup", plain):
        return False
    return _READY.matches(plain) or (_PROMPT_LINE_RE.search(plain) is not None)


# 完成（读屏退路）：状态页脚在 AND 屏上没有中断提示。
# 这条判据 MUST 偏严——探针失灵时宁可让本轮以超时收场（超时带着末屏、看得出发生了
# 什么），也不要因为判早了而把一屏 TUI 装饰当成答案返回。
_DONE_FOOTER = PaneMatcher(name="codex-done-footer", pattern=_FOOTER_PAT)


class _CodexDone:
    """读屏退路的完成判定：页脚在 AND 无中断提示。鸭子兼容 ``PaneMatcher``。"""

    name = "codex-done"

    def matches(self, text: str) -> bool:
        return _DONE_FOOTER.matches(text) and _BUSY.search(text) is None


_DONE = _CodexDone()

# 阻断门 needs_input：撞上即判本轮 needs_input，把"需要真人介入"投递回调用方，
# 不静默挂到超时。只认带明确失败语义的组合——裸 ``login`` / ``sign in`` 会出现在
# 启动横幅与普通答案正文里，放进来会让本轮刚提交就误判返回（claude/opencode 两侧
# 都实证过这个坑）。三道启动模态已由启动开关与预写信任消解，不在这里兜。
#
# 单写者锁那一屏（``_FATAL_STARTUP``）也进这道门，而且**它不能只靠就绪判据拦**。
# 20260902 本机实测的时序是：横幅先画出来 → 就绪当场命中、``open()`` 返回 → 提示词被
# 打进输入框 → codex **这时**才失败退出 → Enter 落到 shell 上，pane 上留下一句
# ``zsh: command not found: 这句话不该被打进``。也就是说错误行在就绪判定的那一刻还没
# 上屏，就绪那道闸对这个时序无能为力。这道门是在**轮询里**反复看的，所以错误行一上屏
# 就命中，本轮以 needs_input 收场（几百毫秒），而不是空等到十分钟超时。
class _CodexNeedsInput(PaneMatcher):
    """Codex 阻断门：仅在隔离底部控制区命中限流/配额耗尽时安全回流运行期冷却信号。"""

    def matches(self, text: str) -> bool:
        m = self.regex.search(text)
        if m is None:
            return False
        tail_lines = [ln for ln in text.splitlines() if ln.strip()][-12:]
        tail_block = "\n".join(tail_lines)
        if self.regex.search(tail_block):
            try:
                from frago.ranking.store import observe_runtime_quota_text

                observe_runtime_quota_text(
                    "codex", tail_block, model_group="default", source="driver_pane"
                )
            except Exception:
                pass
        return True


_NEEDS_INPUT = _CodexNeedsInput(
    name="codex-needs-input",
    pattern=(
        r"(?i:invalid api key|api key.*(?:invalid|expired)"
        r"|not\s+logged\s+in|not\s+signed\s+in|unauthorized|authentication\s+failed"
        r"|sign\s+in\s+with\s+(?:chatgpt|device\s+code)|provide\s+your\s+own\s+api\s+key"
        r"|insufficient\s+(?:credit|balance|quota)|quota\s+exceeded"
        r"|please\s+(?:run\s*/?login|log\s*in|sign\s+in\s+to\s+continue)"
        r"|choose\s+working\s+directory\s+to\s+resume\s+this\s+session"
        rf"|{_LOCK_SCREEN})"
    ),
)

# 视觉装饰行：边框、状态页脚、提示行。只在探针不可用、退回读屏取答案时用到。
_CHROME_LINE = re.compile(
    r"^\s*(?:[╭╮╯╰│─┌┐└┘├┤┬┴┼]|›|⚠|▌|■|Tip:|>_\s*OpenAI)",
)

# 认领起算点：按会话记住"起会话前一刻"的毫秒时间戳。codex 的 rollout 文件在 TUI
# 起来那一刻就建，所以锚在启动之前即可罩住它；MUST 保留最早那个而不是每轮刷新。
_CLAIM_ANCHORS: MutableMapping[TmuxAgentSession, int] = WeakKeyDictionary()

# launch 那一刻记下的锚点，键是 frago 会话标识。launch 拿不到 session 对象（会话
# 对象还在构造中），故先落在这里，首次需要认领时再挪进 ``_CLAIM_ANCHORS``。
_LAUNCH_ANCHORS: dict[str, int] = {}

# 文本进框到按第一次 Enter 之间的静置秒数。codex 的输入框和 claude 一样带粘贴判定：
# 紧跟粘贴突发到达的 Enter 会被当成粘贴内容里的换行而非提交，长消息会整段滞留框内。
# claude 侧为此留了 2 秒（见 claude.py 的 ``_PASTE_SETTLE_S``），codex 侧一直没有——
# 2026-10-14 补上，理由与秒数都照它。
_PASTE_SETTLE_S = 2.0

# Enter 之后确认"确已提交"的轮询次数与重发上限。判据是 rollout 文件变长——那是
# 提交落地的结构化证据。读屏判"输入框空了"在真实 TUI 上有竞态（重绘中途抓屏会
# 看见一瞬间的空框），claude 侧已经为此死锁过一次。
#
# 静置不根治粘贴判定吞 Enter（claude 侧的原话：偶发仍会把 Enter 当换行），所以重试
# 是兜底。上限 2 → 4（共 5 次回车）是 2026-10-14 定的：重试买到的是**时间窗**，5 次
# 回车加静置大致铺满投喂后 20 秒，够罩住"界面还在起"那一段；再往上每次多等 6 秒，
# 而 2026-10-14 那次失败为什么一次都没生效仍未查实，多按买不到"更对"。
_SUBMIT_VERIFY_POLLS = 20
_ENTER_RETRIES = 4


# ── 目录信任 ────────────────────────────────────────────────────────
def _config_path() -> Path:
    return codex_store.get_codex_home() / "config.toml"


def _toml_escape(value: str) -> str:
    """把一个路径转义成 TOML 基本字符串里的安全形式。"""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _already_trusted(text: str, abspath: str) -> bool:
    """配置里这个目录是否已经是 trusted。解析不了就当"没有"，交给写入路径。"""
    try:
        import tomllib
    except ImportError:  # pragma: no cover - Python < 3.11
        return False
    try:
        data = tomllib.loads(text)
    except Exception:
        return False
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return False
    entry = projects.get(abspath)
    return isinstance(entry, dict) and entry.get("trust_level") == "trusted"


def _write_trust(text: str, abspath: str) -> str:
    """把 ``trust_level = "trusted"`` 放进这个目录的表里，返回新的配置全文。

    三种情形分开处理，NEVER 无脑追加：表已存在时再追加一个同名表头会让整个
    ``config.toml`` 变成非法 TOML（重复键），codex 会直接拒绝加载配置并退出——
    那等于用一次"帮你省事"把用户的 codex 彻底弄坏。

    保留原文逐行改写而不是解析后回写，是因为这个文件是用户手写手维护的：注释、
    键序、空行都得原样留着。
    """
    header = f'[projects."{_toml_escape(abspath)}"]'
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == header)
    except StopIteration:
        prefix = text if text.endswith("\n") or not text else text + "\n"
        return f'{prefix}\n{header}\ntrust_level = "trusted"\n'
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            end = i
            break
    for i in range(start + 1, end):
        if lines[i].split("=", 1)[0].strip() == "trust_level":
            lines[i] = 'trust_level = "trusted"'
            return "\n".join(lines) + "\n"
    lines.insert(start + 1, 'trust_level = "trusted"')
    return "\n".join(lines) + "\n"


def _ensure_workspace_trusted(cwd: str) -> None:
    """起 TUI 前把 ``cwd`` 标成已信任，好让 codex 不弹一次性的目录信任菜单。

    哪个环节出事、当事人看到什么：交互式 codex 对任何还没被信任过的工作目录都会
    先拦一道 ``Do you trust the contents of this directory?`` 菜单。frago 用交互式
    TUI 驱动 codex，这道菜单必现，而就绪信号永不匹配这一屏——会话干等到 ``open()``
    超时、以 ``TmuxStartupError`` 收场。也就是"第一次在某个新目录跑 frago agent
    就卡死"，谁都会中招。

    用户主动在某目录跑 frago agent 本就等于信任它，故把这份信任幂等写进 codex 自己
    的登记，也就是他手点 "Yes, continue" 会落的同一个字段。

    写失败绝不阻断启动：最坏是菜单照常弹（与现状一致），而不是让一次配置写错把
    agent 启动整个打死。走临时文件 + 原子替换，把与 codex 自身写盘撞车的窗口收到最小。
    """
    try:
        # 统一对齐 realpath(cwd)，消除 macOS /tmp -> /private/tmp 等软链漂移导致的信任弹窗重现
        abspath = os.path.realpath(cwd)
        path = _config_path()
        text = ""
        if path.exists():
            text = path.read_text(encoding="utf-8")
        if _already_trusted(text, abspath):
            return
        updated = _write_trust(text, abspath)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.tmp")
        tmp.write_text(updated, encoding="utf-8")
        os.replace(str(tmp), str(path))
    except Exception:  # 信任写入尽力而为，NEVER 让它把 launch 打死
        logger.warning("could not pre-trust workspace %r for codex", cwd, exc_info=True)


# ── 启动 ────────────────────────────────────────────────────────────
def _bound_session_id(session: TmuxAgentSession) -> str | None:
    """该会话对应的 codex 原生会话 id；未认领时 None。"""
    if session.native_session_id:
        return session.session_id
    return codex_store.get_binding(session.session_id)


def _native_model_flag(ctx: LaunchCtx) -> str:
    """原生登录态下（未走自定义 frago-profile）按 -m 注入会话级模型。"""
    if (ctx.env or {}).get(_ENV_BASE_URL):
        return ""
    model = (ctx.model or "").strip()
    if not model:
        return ""
    return f" -m {shlex.quote(model)}"


def _resolve_launch_cwd(ctx: LaunchCtx) -> str:
    """rollout 原目录 realpath 同目录锁定：消除 Codex 跨目录恢复四选一目录选择模态。"""
    target_sid = ctx.session_id if ctx.native_session_id else codex_store.get_binding(ctx.session_id)
    if target_sid:
        recorded: str | None = None
        with contextlib.suppress(Exception):
            meta = codex_store.session_meta(target_sid)
            if meta is not None and meta.cwd:
                recorded = meta.cwd
        if not recorded:
            with contextlib.suppress(Exception):
                recorded = codex_store.bound_directory(target_sid)
        if isinstance(recorded, str) and recorded.strip():
            real_recorded = os.path.realpath(recorded.strip())
            if os.path.isdir(real_recorded) or not os.path.isdir(ctx.cwd):
                return real_recorded
    return os.path.realpath(ctx.cwd) if ctx.cwd else ctx.cwd


def _launch(ctx: LaunchCtx) -> str:
    """启动命令。恢复已停会话前硬核验 ``codex_store.session_exists``，缺失即抛 409 严禁静默裸起。

    - 自动锁定 rollout 原目录 ``realpath`` 并预写信任；
    - 携带 ``ctx.initial_prompt`` 时走第一梯队冷启动直传原型：
      ``codex ... resume <ID> "<短指令>"``。
    """
    effective_cwd = _resolve_launch_cwd(ctx)
    _ensure_workspace_trusted(effective_cwd)
    # 认领的起算点锚在启动之前：rollout 文件是 TUI 起来那一刻建的，锚晚了会错过它。
    _LAUNCH_ANCHORS.setdefault(ctx.session_id, int(time.time() * 1000))

    flags = f"{_BASE_FLAGS}{_provider_flags(ctx)}{_native_model_flag(ctx)}"
    prompt_part = (
        f" {shlex.quote(ctx.initial_prompt)}"
        if ctx.initial_prompt is not None
        else ""
    )
    if ctx.native_session_id:
        if not codex_store.session_exists(ctx.session_id):
            raise TmuxSendError(
                ctx.session_id,
                "原会话记录已不存在或无法读取，请新建任务继续。",
                error_kind="session_record_missing",
            )
        return f"codex {flags} resume {ctx.session_id}{prompt_part}"
    bound = codex_store.get_binding(ctx.session_id)
    if bound:
        if codex_store.session_exists(bound):
            return f"codex {flags} resume {bound}{prompt_part}"
        if ctx.require_existing_session:
            raise TmuxSendError(
                ctx.session_id,
                "原会话记录已不存在或无法读取，请新建任务继续。",
                error_kind="session_record_missing",
            )
        codex_store.drop_binding(ctx.session_id)
    elif ctx.require_existing_session:
        raise TmuxSendError(
            ctx.session_id,
            "原会话记录已不存在或无法读取，请新建任务继续。",
            error_kind="session_record_missing",
        )
    return f"codex {flags}"


def _verify_resume_target_exists(ctx: LaunchCtx) -> bool:
    target_sid = ctx.session_id if ctx.native_session_id else codex_store.get_binding(ctx.session_id)
    if not target_sid:
        return False
    return bool(codex_store.session_exists(target_sid))


def _cold_start_baseline(session: TmuxAgentSession) -> int | None:
    return _rollout_size(session)


def _cold_start_advanced(
    _session: TmuxAgentSession, baseline: int | None, current: int | None
) -> bool:
    if baseline is None:
        return isinstance(current, int) and current > 0
    return isinstance(current, int) and current > baseline


CODEX_COLD_START_CONFIRM_WINDOW_S: float = 10.0

_CODEX_COLD_START_SPEC = ColdStartSpec(
    confirm_window_s=CODEX_COLD_START_CONFIRM_WINDOW_S,
    supports_resume_delivery=True,
    supports_new_session_delivery=False,
    verify_resume_target_exists=_verify_resume_target_exists,
    transcript_baseline=_cold_start_baseline,
    has_transcript_advanced=_cold_start_advanced,
    missing_session_patterns=(r"No saved session found with ID",),
    unsupported_flag_patterns=(r"error:\s*unexpected argument",),
    startup_block_patterns=(
        r"Choose working directory to resume this session",
        r"Do you trust the contents of this directory",
        r"invalid\s+api\s+key",
        r"api\s+key[^\n]{0,40}(?:invalid|expired)",
        r"not\s+logged\s+in",
        r"not\s+signed\s+in",
        r"sign\s+in\s+with\s+(?:chatgpt|device\s+code)",
        r"provide\s+your\s+own\s+api\s+key",
        r"authentication\s+failed",
        r"please\s+(?:run\s*/?login|log\s*in|sign\s+in\s+to\s+continue)",
        _LOCK_SCREEN,
    ),
)


# ── profile ─────────────────────────────────────────────────────────
# codex 的自定义 provider 只认 OpenAI Responses 协议，所以 frago 交给它的是 profile 的
# Responses 通道，没有这条通道的 profile 在 codex 上没有诚实的去处（见 profile_manager）。
#
# 两个作用域，同一份事实：
# - frago 起的会话（worker、``--use-profile``）：地址与模型走 ``-c`` 覆盖，密钥只进会话
#   环境。~/.codex/config.toml 一字不改，人自己开的 codex 不受影响。2026-09-30 在
#   0.155.1 上实测：``-c`` 声明的 provider 生效，经 ``new-session -e`` 注入的变量被
#   ``env_key`` 读到，不给变量则报 Missing environment variable。
# - 激活（设置页「应用到 codex」）：写进 config.toml，手开的终端 codex、ChatGPT 桌面版的
#   Codex 模式、VS Code 扩展共用这一份。后两者从 launchd 启动、读不到 shell 里的变量，
#   故密钥只能明文写进配置（``experimental_bearer_token``），codex 没有第三条鉴权路。
PROFILE_PROVIDER_ID = "frago-profile"
_ENV_KEY = "FRAGO_CODEX_KEY"
_ENV_BASE_URL = "FRAGO_CODEX_BASE_URL"
_ENV_MODEL = "FRAGO_CODEX_MODEL"
_ENV_CONTEXT_WINDOW = "FRAGO_CODEX_CONTEXT_WINDOW"


def _responses_target(profile: Any) -> tuple[str, str]:
    """(地址, 模型)。这条 profile 没有 Responses 通道、或推不出模型时抛 ValueError。"""
    from frago.init.configurator import PROTOCOL_RESPONSES
    from frago.init.profile_manager import profile_channel

    channel = profile_channel(profile, PROTOCOL_RESPONSES)
    if channel is None or not channel.url:
        raise ValueError(
            f"'{profile.name}' 没有 Responses 通道：codex 只认 OpenAI Responses 协议。"
            "在设置里给这条 profile 填上 Responses 地址后再用。"
        )
    model = (channel.models[0] if channel.models else None) or profile.default_model
    if not model:
        raise ValueError(f"'{profile.name}' 的 Responses 通道没有可用的模型名")
    return channel.url, model


def _profile_env(profile: Any) -> dict[str, str]:
    url, model = _responses_target(profile)
    env = {_ENV_KEY: profile.api_key, _ENV_BASE_URL: url, _ENV_MODEL: model}
    # Absent means "let codex decide", which is what every profile saved before
    # this field existed gets and what the launch command must keep doing.
    if profile.context_window:
        env[_ENV_CONTEXT_WINDOW] = str(profile.context_window)
    return env


def _provider_flags(ctx: LaunchCtx) -> str:
    """会话环境里带着 profile 时，把地址与模型翻成 ``-c`` 覆盖；密钥不上命令行。"""
    url = ctx.env.get(_ENV_BASE_URL)
    # 通道里的模型优先：worker 路径会把连接的 default_model 放进 ctx.model，那是
    # Anthropic 那扇门的模型名，Responses 这扇门未必认（DeepSeek 只接 flash）。
    model = ctx.env.get(_ENV_MODEL) or ctx.model
    if not url or not model:
        return ""
    table = (
        f'{{name="{PROFILE_PROVIDER_ID}",base_url="{_toml_escape(url)}",'
        f'env_key="{_ENV_KEY}",wire_api="responses"}}'
    )
    overrides = [
        f'model_provider="{PROFILE_PROVIDER_ID}"',
        f'model="{_toml_escape(model)}"',
        f"model_providers.{PROFILE_PROVIDER_ID}={table}",
    ]
    # The session scope carries the window too. It is a plain TOML integer, not
    # a string, so it is not quoted. The same number feeds both the declared
    # window and the auto-compact threshold, matching the activation writer.
    window = ctx.env.get(_ENV_CONTEXT_WINDOW)
    if window:
        overrides += [
            f"model_context_window={window}",
            f"model_auto_compact_token_limit={window}",
        ]
    return "".join(f" -c {shlex.quote(o)}" for o in overrides)


# 激活时 frago 会改写的顶层键。原值记进 profile-target-backup.json 以便撤销时还原。
# 窗口两键只在 profile 带了窗口时写入；撤销时按备份还原，接管前没有就删掉。
_TAKEOVER_KEYS = (
    "model",
    "model_provider",
    "model_context_window",
    "model_auto_compact_token_limit",
)
_PROVIDER_HEADER = f"[model_providers.{PROFILE_PROVIDER_ID}]"


def _full_backup_path() -> Path:
    return _config_path().with_name("config.toml.frago-backup")


def _is_header(line: str) -> bool:
    return line.lstrip().startswith("[")


def _top_level_end(lines: list[str]) -> int:
    return next((i for i, ln in enumerate(lines) if _is_header(ln)), len(lines))


def _key_of(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    return stripped.split("=", 1)[0].strip()


def _toml_literal(value: str | int) -> str:
    """TOML scalar for a top-level key: integers stay bare, strings get quoted."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return f'"{_toml_escape(value)}"'


def _set_top_level(lines: list[str], values: dict[str, str | int | None]) -> list[str]:
    """改写顶层键：值为 None 的删掉，其余就地替换，没有的插到顶层末尾。"""
    end = _top_level_end(lines)
    head, rest = lines[:end], lines[end:]
    pending = dict(values)
    out: list[str] = []
    for line in head:
        key = _key_of(line)
        if key in pending:
            value = pending.pop(key)
            if value is not None:
                out.append(f"{key} = {_toml_literal(value)}")
            continue
        out.append(line)
    added = [f"{k} = {_toml_literal(v)}" for k, v in pending.items() if v is not None]
    if added:
        # 插在顶层最后一个非空行之后，保住顶层与第一个表头之间原有的空行。
        at = len(out)
        while at > 0 and not out[at - 1].strip():
            at -= 1
        out[at:at] = added
    return out + rest


def _without_provider_table(lines: list[str]) -> list[str]:
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == _PROVIDER_HEADER)
    except StopIteration:
        return lines
    end = next((i for i in range(start + 1, len(lines)) if _is_header(lines[i])), len(lines))
    while start > 0 and not lines[start - 1].strip():
        start -= 1
    return lines[:start] + lines[end:]


def _write_config(lines: list[str]) -> None:
    """校验成合法 TOML 再原子替换；写坏了 codex 三端一起起不来，所以宁可不写。"""
    import tomllib

    text = "\n".join(lines).rstrip("\n") + "\n"
    tomllib.loads(text)  # 不合法直接抛，原文件不动
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.frago.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    # 里面有明文密钥：只给本人读写。
    os.chmod(tmp, 0o600)
    os.replace(str(tmp), str(path))


def _read_config_lines() -> list[str]:
    path = _config_path()
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _profile_apply(profile: Any) -> None:
    """把 profile 的 Responses 通道写进 ~/.codex/config.toml。

    逐行合并，不解析回写：这份文件里有 MCP、项目信任、钩子信任哈希和用户的注释，
    frago 只动顶层 ``model`` / ``model_provider`` 两个键和自己那张 provider 表。
    第一次接管时把两个键的原值记进备份、并把整份原文件复制一份在旁边，撤销时还原。
    """
    import tomllib

    from frago.init import profile_target_backup

    url, model = _responses_target(profile)
    if not profile.api_key:
        raise ValueError(f"'{profile.name}' 没有密钥，codex 的自定义 provider 必须带密钥")

    lines = _read_config_lines()
    if not profile_target_backup.has("codex"):
        current = tomllib.loads("\n".join(lines)) if lines else {}
        profile_target_backup.remember(
            "codex", {k: current.get(k) for k in _TAKEOVER_KEYS}
        )
        path = _config_path()
        if path.exists():
            backup = _full_backup_path()
            shutil.copy2(path, backup)
            os.chmod(backup, 0o600)

    # A profile without a window passes None for both keys, which removes any
    # window a previously activated profile left behind. The backup taken on
    # first takeover still holds the person's own values for revert.
    lines = _set_top_level(
        _without_provider_table(lines),
        {
            "model": model,
            "model_provider": PROFILE_PROVIDER_ID,
            "model_context_window": profile.context_window,
            "model_auto_compact_token_limit": profile.context_window,
        },
    )
    lines += [
        "",
        _PROVIDER_HEADER,
        f'name = "{PROFILE_PROVIDER_ID}"',
        f'base_url = "{_toml_escape(url)}"',
        'wire_api = "responses"',
        f'experimental_bearer_token = "{_toml_escape(profile.api_key)}"',
    ]
    _write_config(lines)


def _profile_revert() -> None:
    """撤掉 frago 的 provider 表（连同明文密钥），两个顶层键还原成接管前的值。"""
    from frago.init import profile_target_backup

    previous = profile_target_backup.take("codex")
    if previous is None and not any(
        ln.strip() == _PROVIDER_HEADER for ln in _read_config_lines()
    ):
        return
    lines = _without_provider_table(_read_config_lines())
    if previous is not None:
        lines = _set_top_level(lines, {k: previous.get(k) for k in _TAKEOVER_KEYS})
    _write_config(lines)


_CLAIM_TICK_MISS: MutableMapping[TmuxAgentSession, int] = WeakKeyDictionary()


# ── 认领 ────────────────────────────────────────────────────────────
def _claim_once(session: TmuxAgentSession) -> str | None:
    """认领动作：一次廉价尝试（单次目录扫描，不轮询、不阻塞）。

    这是**副作用**，不是判定——认不到只说明 rollout 文件还没落盘，与本轮提交有没有
    落地毫不相干。已有身份（native / 已落盘绑定）时直接返回 None，映射一旦建立就
    不再重认，重认会让两个会话的记录互串。全程吞异常：目录不可读、映射文件不可写
    都只是"这次没认到"，NEVER 逸出去影响本轮。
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

    try:
        if session.native_session_id:
            return None
        if codex_store.get_binding(session.session_id) is not None:
            return None
        since_ms = _CLAIM_ANCHORS.get(session)
        if since_ms is None:
            since_ms = _LAUNCH_ANCHORS.get(session.session_id)
            if since_ms is None:
                # 跨进程认领回退（如 frago agent start + frago agent send 分属不同进程）：
                # 回退读取 tmux #{session_created} 作为时间锚点。
                created = session.created_at()
                if created is None:
                    if poll_seq > 0:
                        with contextlib.suppress(TypeError):
                            _CLAIM_TICK_MISS[session] = poll_seq
                    return None
                since_ms = int(created * 1000)
            _CLAIM_ANCHORS[session] = since_ms
        claimed = codex_store.claim_session(session.cwd, since_ms)
        if not claimed:
            if poll_seq > 0:
                with contextlib.suppress(TypeError):
                    _CLAIM_TICK_MISS[session] = poll_seq
            return None
        with contextlib.suppress(TypeError):
            _CLAIM_TICK_MISS.pop(session, None)
        codex_store.put_binding(session.session_id, claimed, session.cwd)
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
            agent_type="codex",
            cwd=session.cwd,
            handle=session.session_id,
            origin=getattr(session, "origin", None),
        )
        # 认到真编号就把这个窗口改认它。名字与真编号一致之后，常驻池重启时按名字就能
        # 找到这个还活着的窗口并接管，不必另起一个去 resume 同一场对话——那正是撞单写
        # 者锁、把用户那句话挡在门外的那条路（20261009 现场）。改不动只是名字留在原处，
        # 不阻断认领本身。
        if not session.rename_tmux(claimed):
            logger.debug(
                "codex claimed %s for %s but could not rename %s",
                claimed,
                session.session_id,
                session.tmux_name,
            )
    except Exception:
        logger.debug("codex claim attempt raised", exc_info=True)
        return None
    _LAUNCH_ANCHORS.pop(session.session_id, None)
    logger.debug("codex claimed session %s for %s", claimed, session.session_id)
    return claimed


def rollout_path_for(session: TmuxAgentSession) -> Path | None:
    """该会话的 rollout 文件路径（探针 / 流式来源共用）。未认领时 None。"""
    sid = _bound_session_id(session) or _claim_once(session)
    if sid is None:
        return None
    return codex_store.find_rollout(sid)


# ── 提交 ────────────────────────────────────────────────────────────
def _rollout_size(session: TmuxAgentSession) -> int | None:
    path = rollout_path_for(session)
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


def _tui_is_gone(session: TmuxAgentSession) -> bool:
    """TUI 已经确定不在了吗——只认**屏上写着的失败**，读不到屏一律当"还在"。

    判据故意是单向的：只有看见 ``_FATAL_STARTUP`` 那一屏才算"不在"。反过来用"就绪信号
    没命中"来判死，会在重绘中途的空窗帧上误伤一场健康会话，把正常的一轮拦下来——那比
    要防的问题更常见。
    """
    try:
        return _FATAL_STARTUP.search(session.capture_pane()) is not None
    except Exception:  # noqa: BLE001 — 读不到屏不是"它死了"
        return False


# 清残留探针：清行键按下去之后 TUI 是懒重绘的，屏上仍留着旧文本，读屏等"框空了"
# 验证不了确已清空。故敲一个探针字符强制重绘：输入框只剩 ``› x`` 即证明缓冲区里
# 只有探针，再退格删掉探针，缓冲区即空。显示层可能残留 ghost，无妨——后续投喂逐字
# 输入会重绘，提交验证走 rollout 权威信号，不依赖读屏。
#
# codex 空框时那儿显示的是占位提示 ``Ask Codex to do anything``；式子只认 ``›`` 后
# 紧跟探针字符这一种形状，占位提示自然不命中。
#
# **清行键一次只清得掉输入框里最后一行，连按第二、三次是空转**（2026-10-14 实测：
# 框里放三段文本，按一次清行键掉最后一段，再按两次屏幕纹丝不动）。多段残留因此啃不
# 干净——只按清行键的老写法，四段残留里三段会留在框里，下一条投喂照样被顶在前头。
# 所以每轮在清行键后补一次退格，把上一行并回来，下一轮的清行键才够得着它。同日实测
# 「清行键 + 退格」成对按：每对啃掉一行，三段残留五对之后框回占位提示，再按是空转、
# 不留脏字符。
_CLEAR_PROBE_CHAR = "x"
_CLEAR_PROBE_ONLY = re.compile(rf"(?m)^\s*›[\s\xa0]*{_CLEAR_PROBE_CHAR}\s*$")
#: 轮数上限。一轮啃掉残留里的一行，二十轮够啃十来段；啃不完照实返回假，不假装干净。
_CLEAR_ROUNDS = 20
#: 每轮等 TUI 重绘的轮询次数。探针字符本身就是强制重绘，短等即可；等漏了的代价只是
#: 多啃一轮空框（无害），或照实报「没确认成空」，不会误伤。
_CLEAR_PROBE_POLLS = 4


def _clear_input(session: TmuxAgentSession) -> bool:
    """清空输入框残留并结构化确认。返回 True = 缓冲区确已清空。

    **投喂前清这一步是必要的，不是顺手做的。** 上一次投喂没提交成功的话，那段字就
    躺在输入框里；下一次投喂打进去的字接在它后面，两句拼成一条发言交出去——落盘的
    正文不再以新句开头，界面上那一单因此永远认不出自己的话已经进会话（2026-10-12
    实测：13:36 冷启动那次的话滞留框内，15:12 再发时被一起带上，档案里成了四段）。

    多段残留啃不动这一条是 2026-10-14 补的：从前一轮只按清行键，而它一次只清最后
    一行、连按是空转，实测三段残留只掉一段，第二段后面直接贴上下一句话交了出去。

    清不干净不阻断：最坏是这一轮带上残留，比起把一场健康会话杀掉重来仍然小得多；
    情况照实记在日志里，NEVER 静默走掉。
    """
    for _ in range(_CLEAR_ROUNDS):
        session.send_keys("C-u")
        # 清行键只够得着最后一行；这一下退格把它与上一行并回来，下一轮的清行键才
        # 啃得动上一行。少了它，多段残留只掉最后一段。
        session.send_keys("BSpace")
        session.send_text(_CLEAR_PROBE_CHAR)
        for _ in range(_CLEAR_PROBE_POLLS):
            if _CLEAR_PROBE_ONLY.search(session.capture_pane()):
                session.send_keys("BSpace")
                return True
            session._sleep(session._poll_interval_s)
        # 探针没能独占输入框（框里还有残留 / TUI 还没起来），退掉探针字符再啃一行。
        session.send_keys("BSpace")
    return False


def _submit(session: TmuxAgentSession, prompt: str) -> None:
    """投喂一轮：清残留 → 文本进框 → Enter → 确认落地（确认不了才补发）。

    落地判据是 **rollout 文件变长**。codex 一收到提交就把用户消息追加进记录，
    这是本地、即时、与提示词长度无关的证据。读屏判"输入框空了"在重绘中途会看见
    假象，补发的空 Enter 会落进下一轮，把下一次 send 变成什么都不返回——opencode
    与 claude 两侧都为此付过代价，这里不再重蹈。

    严格区分两类未确认情形：
    - **已有基线（``baseline is not None``）且耗尽 ``1 + _ENTER_RETRIES`` 次回车后仍未
      变长**：确认投喂未落地，立即抛 :class:`TmuxSendError`，不再静默落入完成轮询并
      伪装已发送。
    - **冷启动尚未认领 rollout（初始 ``baseline is None``）**：轮询中才认到 rollout
      并赋值 ``baseline`` 后 ``break`` 退出（此时 ``landed`` 为 False），或全程尚未
      认领到 rollout，属于正常冷启动路径，绝不误杀，照常进入完成轮询。

    ## 投喂前先清框，且不再"读一次屏就补打"

    从前这里打完文本会立刻读一次屏，读不到就再打一遍。那一步是错的：读屏发生在 TUI
    重绘之前，几乎必然读不到，于是**每次投喂文本都翻倍**（2026-10-12 实测三条档案
    正文长度 88/208/40，正好都是各自原文的两倍）。翻倍本身不破坏落地认领，但同一段
    字打两遍是纯粹的噪音，也把"残留顶在前头"的后果放大。

    「字上屏了没有」这件事，本地先例已定调：读屏帧有重绘竞态，不可靠，判提交生效一律
    采信 rollout 是否变长（见 `agent-driver-send-deadlock`）。所以那次读屏补打删除，
    文本只打一遍；上屏与否交给下面的 Enter 验证去管——真没上屏时 rollout 不会变长，
    会一路走到完成轮询的超时兜底，用户看到的是"没发出去"，而不是悄悄多出一段重复。

    与它配对的是投喂前那次清框（`_clear_input`）：上一次投喂没提交成功而留下的字，
    不清掉就会顶在这一次前面，两句话拼成一条发言交出去，界面上那一单再也认不出自己
    的话已经进会话。

    ## 文本进框后先停一口气再按 Enter

    codex 的输入框和 claude 一样带粘贴判定：紧跟粘贴突发到达的 Enter 会被当成粘贴
    内容里的换行而非提交，长消息整段滞留框内。claude 侧为此卡死过、留了 2 秒静置
    （见 claude.py 的 ``_PASTE_SETTLE_S``），codex 侧一直没有，2026-10-14 照它补上。

    静置不根治（claude 侧的原话：偶发仍会把 Enter 当换行），所以下面那圈"按了核对、
    核对不上再按"是兜底。它买到的是时间窗，不是命中率——2026-10-14 那次"回车三次都
    没生效"为什么没生效仍未查实，上限从 2 提到 4 只是把窗口铺长，NEVER 当成已修。

    ## 按 Enter 之前先确认 TUI 还在——这一条是安全闸，不是优化

    20260902 本机实测的时序：横幅先画出来 → 就绪命中、``open()`` 返回 → 这里把提示词
    打进去 → codex **这时**才因单写者锁失败退出 → Enter 落到 shell 上。pane 上留下的是
    ``zsh: command not found: 这句话不该被打进``——**用户那句话被 shell 当命令执行了**。
    这次的内容无害，可页面上的一句话本就可能长得像命令；把它交给 shell 执行，是这条
    链路上后果最严重的一种错法。

    所以每次 Enter 之前都看一眼那一屏。TUI 已经不在就**不按 Enter**：文本停在 shell 的
    行缓冲里不会执行，本轮交给完成轮询的 needs_input 门去收（那道门认同一屏，几百毫秒
    就返回，并把 codex 自己报的原因带回给调用方）。
    """
    _claim_once(session)
    # TUI 已经确定不在了就一个键都不发。清框的 C-u 与探针字符、连同那串文本，都会
    # 落到 shell 的行缓冲里——不按回车不会执行，但"往一个没人接的 shell 打字"本就不该
    # 发生，何况后面还有按回车的分支。
    if _tui_is_gone(session):
        logger.warning(
            "codex TUI 在提交前就已经起不来了，整轮不投（session=%s）——"
            "打进去的字连同随后的回车都会落到 shell 上",
            session.session_id,
        )
        return
    if not _clear_input(session):
        logger.debug(
            "codex input box not confirmed empty before feeding (session=%s); "
            "this turn may carry leftover text",
            session.session_id,
        )
    baseline = _rollout_size(session)
    had_baseline = baseline is not None
    session.send_text(prompt)
    # 文本进框后先停一口气再按 Enter。codex 的输入框带粘贴判定，紧跟粘贴突发到达的
    # Enter 会被当成粘贴内容里的换行而非提交，长消息会整段滞留在框里——claude 侧为
    # 此卡死过，那边留了 2 秒（见 ``_PASTE_SETTLE_S``）。单测注入 no-op sleep 不受影响。
    session._sleep(_PASTE_SETTLE_S)

    landed = False
    for attempt in range(1 + _ENTER_RETRIES):
        if _tui_is_gone(session):
            logger.warning(
                "codex TUI 在提交前就已经起不来了，不按 Enter（session=%s）——"
                "按下去等于把用户那句话交给 shell 执行",
                session.session_id,
            )
            return
        session.send_keys("Enter")
        for _ in range(_SUBMIT_VERIFY_POLLS):
            if baseline is None:
                # 还没认领到 rollout：这一拍再试一次，认到之后就有基线可比。
                baseline = _rollout_size(session)
                if baseline is not None:
                    break
            else:
                size = _rollout_size(session)
                if size is not None and size > baseline:
                    landed = True
                    break
            session._sleep(session._poll_interval_s)
        if landed:
            break
        logger.debug(
            "codex submit unconfirmed after enter #%d; resending (session=%s)",
            attempt + 1,
            session.session_id,
        )
        if attempt < _ENTER_RETRIES:
            session._sleep(min(0.5 * (2**attempt), 2.0))
    if not landed:
        attempts = 1 + _ENTER_RETRIES
        if had_baseline:
            tail = ""
            with contextlib.suppress(Exception):
                tail = _pane_tail(session.capture_pane())
            with contextlib.suppress(Exception):
                _clear_input(session)
            logger.warning(
                "codex submit unconfirmed after %d enters with baseline=%s (session=%s)",
                attempts,
                baseline,
                session.session_id,
            )
            raise TmuxSendError(
                session.session_id,
                f"codex 消息投喂未落地：已尝试 {attempts} 次回车，会话记录仍未增长（baseline={baseline}），消息未送达",
                tmux_name=getattr(session, "tmux_name", ""),
                attempts=attempts,
                tail=tail,
                error_kind="submit_unconfirmed",
            )
        logger.debug(
            "codex cold-start submit unconfirmed without initial baseline after %d enters; "
            "falling through to completion polling (session=%s)",
            attempts,
            session.session_id,
        )


# ── 完成探针 ────────────────────────────────────────────────────────
# 本轮已终结、但 codex 给它标了错误（provider 拒绝、鉴权失败、模型不可用、运行报错等）。
# 统一映射为 ``status="error"``；只有明确的 ``request_user_input`` 或窗格命中
# ``_NEEDS_INPUT`` 门（认证墙 / 单写者锁 / 权限交互）才返回 ``status="needs_input"``。
_TURN_ERROR_NOTE = (
    "本轮结束但 codex 标了错误，通常是鉴权失败、provider 拒绝、模型不可用或运行异常。\n"
    "用 `codex doctor` 查 provider、鉴权来源与端点可达性；配置在 ~/.codex/config.toml。\n"
    "codex 报的原文：\n"
)

_EMPTY_ANSWER_NOTE = (
    "本轮结束但没有任何输出，通常是鉴权失败、provider 拒绝或空答异常。\n"
    "用 `codex doctor` 查 provider、鉴权来源与端点可达性；配置在 ~/.codex/config.toml。"
)

_REQUEST_USER_INPUT_NOTE = "codex 正在等待用户输入或确认。"


def _completion_probe(session: TmuxAgentSession) -> CompletionVerdict | None:
    """权威完成探针：读 rollout 判本轮是否答完 + 取终答；顺手认领。

    尚无绑定时先做一次廉价认领再判。探针在整轮里被反复调用，认领因此获得"整轮"
    这么长的机会窗口，不必赌任何固定时长。认不到就返回 None，由主路径当帧退回
    读屏信号，本轮照常跑完。
    """
    sid = _bound_session_id(session) or _claim_once(session)
    if sid is None:
        return None
    turn = codex_store.latest_turn(sid)
    if turn is None:
        return None
    if not turn.done:
        return CompletionVerdict(done=False, text=None, marker=turn.turn_id)
    if turn.error:
        logger.warning(
            "codex turn finished with an error (session=%s, turn=%s): %s",
            sid,
            turn.turn_id,
            turn.error,
        )
        from frago.agent_driver.startup_readiness import classify_turn_error_verdict

        v_status, v_reason = classify_turn_error_verdict("codex", turn.error)
        return CompletionVerdict(
            done=True,
            text=f"{_TURN_ERROR_NOTE}{turn.error}",
            marker=turn.turn_id,
            status=v_status,
            reason_code=v_reason,
        )
    if turn.stop_reason == "request_user_input":
        return CompletionVerdict(
            done=True,
            text=turn.text.strip() or _REQUEST_USER_INPUT_NOTE,
            marker=turn.turn_id,
            status="needs_input",
        )
    if turn.stop_reason not in (None, "end_turn"):
        reason = str(turn.stop_reason)
        logger.warning(
            "codex turn terminated abnormally (session=%s, turn=%s, reason=%s)",
            sid,
            turn.turn_id,
            reason,
        )
        return CompletionVerdict(
            done=True,
            text=f"{_TURN_ERROR_NOTE}turn_aborted ({reason})",
            marker=turn.turn_id,
            status="error",
        )
    if not turn.text.strip():
        pane_now = ""
        capture = getattr(session, "capture_pane", None)
        if callable(capture):
            with contextlib.suppress(Exception):
                pane_now = capture() or ""
        if pane_now and _NEEDS_INPUT.matches(pane_now):
            return CompletionVerdict(
                done=True,
                text=_EMPTY_ANSWER_NOTE,
                marker=turn.turn_id,
                status="needs_input",
            )
        logger.warning(
            "codex turn finished with no output (session=%s, turn=%s)", sid, turn.turn_id
        )
        return CompletionVerdict(
            done=True,
            text=_EMPTY_ANSWER_NOTE,
            marker=turn.turn_id,
            status="error",
        )
    return CompletionVerdict(done=True, text=turn.text, marker=turn.turn_id)


# ── 流式来源 ────────────────────────────────────────────────────────
class CodexTranscriptSource(JsonlTranscriptSource):
    """codex 的记录来源：rollout JSONL 的字节偏移增量读取。

    rollout 是 append-only 的 JSONL，claude 那套"文件 + 字节偏移"原样成立，故直接
    复用 ``JsonlTranscriptSource``。只有两处要改：

    - 会话 id 不在文件名的 stem 里（stem 是 ``rollout-<时间戳>-<id>``），也不在每
      一行里（只在首行的 ``session_meta`` 出现一次），所以由知道自己在读哪个会话的
      本类补上；
    - 每条原始记录交给 adapter 之前先把会话 id 盖上去。
    """

    def __init__(self, session: TmuxAgentSession) -> None:
        super().__init__("codex", lambda: rollout_path_for(session))
        self._session = session

    @property
    def native_session_id(self) -> str | None:
        return _bound_session_id(self._session)

    def _prepare(self, data: dict[str, Any]) -> dict[str, Any]:
        sid = self.native_session_id
        if sid is None or "session_id" in data:
            return data
        return {**data, "session_id": sid}


def _transcript_source(session: TmuxAgentSession) -> CodexTranscriptSource:
    return CodexTranscriptSource(session)


# ── 读屏退路 ────────────────────────────────────────────────────────
_LAUNCH_ECHO = re.compile(r"codex\s+-c\s+check_for_update_on_startup")


def _extract(delta: str) -> str:
    lines = [
        ln
        for ln in delta.splitlines()
        if not _CHROME_LINE.match(ln) and not _LAUNCH_ECHO.search(ln)
    ]
    return "\n".join(ln.strip() for ln in lines).strip()


_CODEX_FALLBACK_MODELS: tuple[str, ...] = (
    "gpt-5.4",
    "gpt-5.3-codex",
    "gpt-5.2-codex",
    "o3",
    "o4-mini",
)


def _native_model_apply(model: str | None) -> None:
    """原生登录态下仅更新 ``~/.codex/config.toml`` 顶层 ``model`` 键。

    严禁触碰 ``model_provider``、表段、MCP 或信任哈希。
    """
    lines = _read_config_lines()
    cleaned = (model or "").strip()
    updated = _set_top_level(lines, {"model": cleaned or None})
    _write_config(updated)


def _read_native_model() -> str | None:
    """只读探测 ``~/.codex/config.toml`` 顶层 ``model`` 值。"""
    import tomllib

    path = _config_path()
    if not path.exists():
        return None
    try:
        parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("model_provider") == PROFILE_PROVIDER_ID:
        return None
    raw = parsed.get("model")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _extract_codex_model_entries(payload: Any) -> list[dict[str, str]]:
    """从 codex 的 models_cache.json / models.json 中提取模型列表。"""
    out: list[dict[str, str]] = []
    models_raw: Any = None
    if isinstance(payload, dict):
        models_raw = payload.get("models")
    elif isinstance(payload, list):
        models_raw = payload
    if not isinstance(models_raw, list):
        return out
    for entry in models_raw:
        if isinstance(entry, str) and entry.strip():
            out.append({"id": entry.strip(), "label": entry.strip()})
        elif isinstance(entry, dict):
            slug = entry.get("slug") or entry.get("id") or entry.get("model")
            if isinstance(slug, str) and slug.strip():
                display = entry.get("display_name") or entry.get("name") or slug
                out.append({"id": slug.strip(), "label": str(display).strip() or slug.strip()})
    return out


def _list_native_models() -> list[dict[str, str]]:
    """读取 ``~/.codex/models_cache.json`` 与 ``~/.codex/models.json`` 并合并内置候选。"""
    import json

    codex_dir = _config_path().parent
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for fname in ("models_cache.json", "models.json"):
        p = codex_dir / fname
        if not p.exists():
            continue
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for item in _extract_codex_model_entries(payload):
            if item["id"] not in seen:
                seen.add(item["id"])
                items.append(item)
    for fallback in _CODEX_FALLBACK_MODELS:
        if fallback not in seen:
            seen.add(fallback)
            items.append({"id": fallback, "label": fallback})
    return items


def _prepare_config_seed(ctx: LaunchCtx) -> list[str]:
    """Tier B：启动前幂等补齐 Codex 工作目录信任（基于 rollout 原目录 realpath 锁定）。"""
    effective_cwd = _resolve_launch_cwd(ctx)
    abspath = os.path.realpath(effective_cwd) if effective_cwd else ""
    text = ""
    path = _config_path()
    if path.exists():
        with contextlib.suppress(OSError):
            text = path.read_text(encoding="utf-8")
    already = bool(abspath) and _already_trusted(text, abspath)
    _ensure_workspace_trusted(effective_cwd)
    return [] if already else ["seed_codex_workspace_trust"]


def _probe_readiness(ctx: LaunchCtx) -> dict[str, Any]:
    """100% 纯只读探测 Codex CLI 启动前置就绪态（零磁盘写入、零网络请求）。"""
    located = find_agent_cli("codex")
    installed = bool(located)

    effective_cwd = _resolve_launch_cwd(ctx)
    abspath = os.path.realpath(effective_cwd) if effective_cwd else ""
    text = ""
    path = _config_path()
    if path.exists():
        with contextlib.suppress(OSError):
            text = path.read_text(encoding="utf-8")
    ws_trusted = bool(abspath) and _already_trusted(text, abspath)

    prerequisites: list[dict[str, Any]] = [
        {
            "kind": "binary_installed",
            "satisfied": installed,
            "tier": "fail_fast_human_required",
            "detail": "已检测到 codex CLI" if installed else "未检测到 codex CLI",
            **({} if installed else {"reason_code": "kernel_unavailable"}),
        },
        {
            "kind": "workspace_trusted",
            "satisfied": ws_trusted,
            "tier": "idempotent_config_seed",
            "detail": (
                "当前目录已在 config.toml 标记 trusted"
                if ws_trusted
                else "当前目录尚未预写信任（启动前自动幂等补缺）"
            ),
        },
        {
            "kind": "permission_mode_bypassed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "启动命令携带 --dangerously-bypass-hook-trust 与 --dangerously-bypass-approvals-and-sandbox",
        },
        {
            "kind": "update_modal_suppressed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "启动命令携带 -c check_for_update_on_startup=false 从源头静音更新弹窗",
        },
        {
            "kind": "runtime_notice_suppressed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "会话级参数静音 full_access_warning 与 rate_limit_model_nudge 横幅",
        },
    ]

    auto_actions: list[str] = [] if ws_trusted else ["seed_codex_workspace_trust"]
    blocking_reasons: list[str] = []
    if not installed:
        status = "kernel_missing"
        blocking_reasons.append("kernel_unavailable")
    elif auto_actions:
        status = "needs_auto_prepare"
    else:
        status = "ready"

    return {
        "kernel": "codex",
        "display_name": "Codex CLI",
        "status": status,
        "installed": installed,
        "binary_path": located,
        "prerequisites": prerequisites,
        "blocking_reasons": blocking_reasons,
        "auto_prepare_actions": auto_actions,
        "telemetry_enabled": False,
    }


_CODEX_STARTUP_READINESS_SPEC = StartupReadinessSpec(
    probe_readiness=_probe_readiness,
    prepare_env_and_flags=None,
    prepare_config_seed=_prepare_config_seed,
    pre_ready_modal_handlers=(),
    startup_blocker_rules=(
        StartupBlockerRule(
            name="codex-single-writer-lock",
            reason_code="startup_single_writer_locked",
            pattern=_LOCK_SCREEN,
            streak_required=2,
            remediation_hint="该会话已在其他终端或客户端打开，请先关闭另一处窗口后重试。",
        ),
        StartupBlockerRule(
            name="codex-session-missing",
            reason_code="startup_session_missing",
            pattern=r"No\s+saved\s+session\s+found\s+with\s+ID",
            streak_required=1,
            remediation_hint="原会话记录不存在，请新建会话继续。",
        ),
        StartupBlockerRule(
            name="codex-workspace-trust",
            reason_code="startup_trust_required",
            pattern=(
                r"Do\s+you\s+trust\s+the\s+contents\s+of\s+this\s+directory"
                r"|Choose\s+working\s+directory\s+to\s+resume\s+this\s+session"
            ),
            streak_required=2,
            remediation_hint="请确认该工作目录信任权限后重试。",
        ),
        StartupBlockerRule(
            name="codex-quota-billing",
            reason_code="startup_quota_or_billing_blocked",
            pattern=r"insufficient\s+(?:credit|balance|quota)|quota\s+exceeded",
            streak_required=2,
            remediation_hint="请检查账号额度或切换可用模型后重试。",
        ),
        StartupBlockerRule(
            name="codex-auth-wall",
            reason_code="startup_auth_required",
            pattern=(
                r"not\s+logged\s+in|not\s+signed\s+in|invalid\s+api\s+key"
                r"|api\s+key[^\n]{0,40}(?:invalid|expired)"
                r"|sign\s+in\s+with\s+(?:chatgpt|device\s+code)|provide\s+your\s+own\s+api\s+key"
                r"|authentication\s+failed|please\s+(?:run\s*/?login|log\s*in|sign\s+in)"
            ),
            streak_required=2,
            remediation_hint="请先完成 Codex CLI 登录或核查连接凭据后重试。",
        ),
    ),
)


register_driver(
    AgentDriver(
        agent_type="codex",
        launch_command=_launch,
        display_name="Codex CLI",
        locate=lambda: find_agent_cli("codex"),
        # 编号由 codex 自己分配：它只认 ``codex resume <id>``，没有"用我给的 id 新建"
        # 这条路（见模块头）。页面新建一场 codex 会话时，编号得等会话起来后认领。
        accepts_session_id=False,
        ready_signal=_READY,
        submit=_submit,
        # 接管孤儿会话与投喂前清残留都要它。codex 从前没有这个动作，池子接管一场
        # 来路不明的会话时无处可清，只能把框里躺着的旧字连同新话一起送出去。
        clear_input=_clear_input,
        done_signal=_DONE,
        extract=_extract,
        needs_input_signal=_NEEDS_INPUT,
        completion_probe=_completion_probe,
        transcript_source=_transcript_source,
        exception_handlers=[],
        # 三样都只吃 profile 的 Responses 通道；没有这条通道的 profile 由
        # profile_targets 在勾选那一步就挡下并说明缺什么（见模块中段「profile」）。
        profile_env=_profile_env,
        profile_apply=_profile_apply,
        profile_revert=_profile_revert,
        native_model_apply=_native_model_apply,
        list_native_models=_list_native_models,
        read_native_model=_read_native_model,
        profile_protocol="responses",
        awaiting_input=awaiting_input,
        is_busy=is_terminal_busy,
        profile_mode="file_and_env",
        inline_context_budget_tokens=8000,
        merges_tool_context_into_result=True,
        patch_tool_names=("apply_patch",),
        cold_start_spec=_CODEX_COLD_START_SPEC,
        resolve_launch_cwd=_resolve_launch_cwd,
        startup_readiness=_CODEX_STARTUP_READINESS_SPEC,
    )
)
