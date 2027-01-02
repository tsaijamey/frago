"""opencode TUI driver。

屏幕信号全部来自 opencode 1.17.10 与 1.18.0 上的真实 pane 实测，两版一致：
- 就绪：输入框自身的页脚行 ``┃  Build · <模型> <厂商>``（行首框线、不带耗时），全新
  会话与 ``-s`` 续接回放后都在；并列保留占位提示 ``Ask anything``，它只在输入框从未
  被用过时出现。
- 提交：**单次 Enter**。旧版本要连发两次，当前版本单次即提交，多敲的一次会落进
  下一轮输入框留下脏字符。send-keys 文本上屏有渲染时序，提交前重抓 pane 确认
  文本进框；Enter 之后再按会话库确认本轮确已落地（理由见
  ``_SUBMIT_VERIFY_WINDOW_S``）。确认不了 NEVER 直接补发——先看输入框里还有没有
  提示词的尾段（``_still_in_input_box``），有残留才补发，框已空就是提交早已成功。
- 忙碌：页脚 ``esc interrupt``。
- 完成（屏幕）：页脚 ``▣ Build · <模型> · 3.1s``。它只作为**无会话库时的退路**：
  实测两轮跑完后屏上同时留着两条完成标记、连耗时数字都一样，读屏连"这条属于
  哪一轮"都分辨不了。权威判定一律走 ``_completion_probe``。
- 更新模态：首启可能弹、已是最新版时不弹，故必须"看到才处理"。

会话身份是认领来的：opencode 不接受"用我给的 id 建会话"，只接受 ``-s`` 续接，
而会话行在首轮提交那一刻才建。所以认领的**起算点**锚在提交之前，而认领这个动作
本身贯穿整轮：提交后试一次，之后每次完成探针再试一次，会话行什么时候出现就什么
时候认到。认不到 NEVER 让本轮失败、NEVER 影响补发 Enter 的决定。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from frago.agent_driver.driver import (
    AgentDriver,
    ColdStartSpec,
    CompletionVerdict,
    ExceptionHandler,
    LaunchCtx,
    PaneMatcher,
    PreReadyModalHandler,
    StartupBlockerRule,
    StartupReadinessSpec,
    register_driver,
)
from frago.agent_driver.tmux_session import TmuxAgentSession, TmuxSendError
from frago.compat import find_agent_cli
from frago.session import opencode_store

if TYPE_CHECKING:
    from collections.abc import Callable, MutableMapping

    from frago.init.profile_manager import APIProfile
    from frago.session.parser import ParsedRecord

logger = logging.getLogger(__name__)

# 就绪：输入框自身的页脚行 "┃  Build · <model> <provider>"（行首框线、不带耗时），
# 全新会话与 ``opencode -s`` 续接回放后都在；并列保留占位提示 "Ask anything"，它只在
# 输入框从未被用过时出现。MUST 不匹配完成行 "▣ Build · <model> · 1.7s"。
_READY = PaneMatcher(
    name="opencode-ready",
    pattern=r"(?m)^\s*┃\s*Build\s*·|Ask anything",
)
# 完成（屏幕退路）：底部那条带耗时的页脚。两版都要认：
#   1.18：``▣  Build · <model> · 1.7s``
#   2.0 ：``     Build · <model> · 1.3s · 48.0 tok/s``——**前缀的 ``▣`` 没有了**，
#        尾部多了吞吐。只认 ``▣`` 会让 2.0 上这条路彻底失配（2026-10-09 实测）。
# 判据落在"有 Build、且带一个 ``<数字>s`` 的耗时"上：底下那行常驻的
# ``Build · <model> <provider>`` 状态栏没有耗时，不会误命中（而 ``220ms`` 这类以
# ``ms`` 结尾的也不会——``[\d.]+s`` 要求 s 紧跟数字，``220m`` 不满足）。
_DONE = PaneMatcher(name="opencode-done", pattern=r"Build\b.*·\s*[\d.]+s\b")
# 忙碌：页脚的中断提示 ``esc interrupt`` / ``esc to interrupt`` / ``esc to cancel``
# 或活跃进度转轮行（仅截取非空末 8 行，避免历史 scrollback 残片误命中）。
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BUSY_INTERRUPT = re.compile(r"(?i:\besc\s+(?:to\s+)?(?:interrupt|cancel)\b)")
_BUSY_SPINNER = re.compile(r"(?m)^\s*[✻✽✶✢✳✺✷✸✹✦·*∗•◦⠋⠙⠹⠸⠼⠴⠦⠧][^\n]*…")


def is_terminal_busy(pane: str) -> bool:
    """判断 opencode 终端窗格末屏是否正处于忙碌生成态（仅检查底部控制区末 8 行非空）。"""
    if not pane:
        return False
    plain = _ANSI_ESCAPE_RE.sub("", pane)
    lines = [ln for ln in plain.splitlines() if ln.strip()]
    if not lines:
        return False
    tail = "\n".join(lines[-8:])
    return bool(_BUSY_INTERRUPT.search(tail) or _BUSY_SPINNER.search(tail))


# 启动期 Update 模态。
_UPDATE_MODAL = PaneMatcher(name="opencode-update", pattern=r"(?i)\bUpdate\b.*available")

# 授权框的两个结构特征。opencode 的权限询问是个模态三选一菜单，标题文案随权限
# 类型变（实测四种措辞互不相同：``Access external directory ~/...`` /
# ``Allow opencode to access this directory`` / ``external directory access
# required`` / ``Grant permission to edit files outside``），只有框本身的骨架稳定，
# 故只认骨架、NEVER 认某一句自然语言措辞：
#   ① 标题行 ``△ Permission required``——图标与其后的说明都会变，``Permission
#      required`` 这个词组是稳定的；
#   ② 选项行三个动作同屏出现——三选一菜单的结构特征，散文里不会三个一起冒出来。
#      第二个动作的文案在 2.0 改了名：1.18 是 ``Allow always``，2.0 是
#      ``Always allow``（2026-10-09 从 2.0.20 的界面常量里核出），故两个都认。
# 任一命中即判 needs_input。20260726 现场：一个跨目录授权框没被认出来，本轮空等
# 满 600 秒超时才返回，且超时文本读不出发生了什么——十分钟静默黑洞。
#
# ``session_env`` 已预放行编辑 / 命令执行 / 网络抓取 / 跨目录访问四类，覆盖范围内
# 不会再弹这个框；覆盖不到的类型（opencode 将来新增的权限档、用户配置显式 deny
# 的路径）仍会弹，届时 MUST 秒级返回而不是空等。
_PERMISSION_TITLE = r"Permission\s+required"
_PERMISSION_MENU = (
    r"(?=[\s\S]*Allow\s+once)"
    r"(?=[\s\S]*Allow\s+always|[\s\S]*Always\s+allow)"
    r"(?=[\s\S]*Reject)"
)

# 阻断门 needs_input：撞上即判本轮为 needs_input，把"需要你介入"投递回调用方，
# 不静默挂到超时。只认带明确失败语义的组合——NEVER 放裸 ``login`` / ``sign in``
# 这类良性提示词，它们会出现在启动横幅与普通答案正文里，当帧误判会让本轮在刚
# 提交时就以 needs_input 提前返回（claude 侧 20260717 已实证过这个坑）。
class _OpencodeNeedsInput(PaneMatcher):
    """OpenCode 阻断门：仅在隔离底部控制区命中限流/配额耗尽时安全回流运行期冷却信号。"""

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
                    "opencode", tail_block, model_group="default", source="driver_pane"
                )
            except Exception:
                pass
        return True


_NEEDS_INPUT = _OpencodeNeedsInput(
    name="opencode-needs-input",
    pattern=(
        r"(?i:invalid api key|api key.*(?:invalid|expired)"
        r"|not\s+logged\s+in|unauthorized|authentication\s+failed"
        r"|credit balance is too low|insufficient\s+(?:credit|balance|quota)"
        r"|please\s+(?:run\s*/?login|log\s*in|sign\s+in\s+to\s+continue)"
        rf"|{_PERMISSION_TITLE}|{_PERMISSION_MENU})"
    ),
)

_CHROME_LINE = re.compile(
    r"^\s*(?:[╭╮╯╰│─┌┐└┘├┤┬┴┼]|▣\s*Build|>\s*$|Ask anything)",
)

@dataclass(frozen=True)
class _ClaimAnchor:
    """一次认领的全部依据：从哪一刻起算、拿哪段正文去对号。

    两者 MUST 出自同一次提交（首轮那次）：会话行是那一刻建的，尾段是那一刻提交的
    提示词的一部分。
    """

    since_ms: int
    prompt_tail: str


# 认领 NEVER 用固定窗口——这条是用真实 opencode 1.18.0 量出来的，不是推测。
#
# 实测「按下回车 → 会话行出现在会话库」的延迟：31 字 0.4 秒，2176 字 4.8 秒，
# 3519 字 **33 秒**。延迟主要花在首轮的两次 frago-hook 注入上（每次外调二进制），
# 随提示词长度与钩子耗时浮动，没有哪个固定秒数是安全的：曾用 20 拍 × 0.3 秒 = 6 秒，
# 3519 字那一例差 27 秒；改成 30 秒，同一例仍差 3 秒。继续调大只是接着赌。
#
# 超窗一次的完整后果（有现场日志为证）：认不到 → 没有绑定 → 完成探针全程弃权 →
# 本轮答案退回读屏 → 返回的是 TUI 的页脚与状态栏而不是模型的回答。
#
# 所以认领不再是"提交那一下的一锤子买卖"，改挂在整轮生命周期上：起算点锚在提交
# 之前（会话行必然晚于它）并按会话存下来，之后提交路径试一次、每次完成探针再试
# 一次——探针本来就在整轮里被反复调用，认领因此自然获得"整轮"这么长的机会窗口，
# 不需要任何固定时长。会话行 33 秒才出现也无妨：本轮跑到那之后的任何一拍都能认到。
#
# 认领的起算点：按会话记住"首次提交前一刻"的毫秒时间戳，供本轮后续各处复用。
# MUST 保留最早那个而不是每轮刷新——会话行是首轮提交那一刻建的，锚点往后挪就
# 再也罩不住它。认到之后立刻清掉；表随会话对象一起消亡（弱引用键），不留残留。
#
# 尾段与起算点记在一起，同一个 setdefault：认领的判据是"这场会话收到的头一句
# 用户消息的正文里含我这次提交的那句话"，而那条用户消息是**首轮**建出来的，所以
# 判据 MUST 用首轮那份提示词的尾段——第二轮再提交时换一份提示词，拿新的尾段去认
# 那条首轮消息，只会永远认不到（见 ``opencode_store.claim_session``）。
_CLAIM_ANCHORS: MutableMapping[TmuxAgentSession, _ClaimAnchor] = WeakKeyDictionary()

# Enter 发出后给 TUI 重绘留的结算时间（秒）与重发上限。
#
# opencode 的 TUI 有粘贴检测：紧随粘贴突发到达的 Enter 会被当成粘贴内容里的换行
# 而不是提交，整段文本滞留输入框。frago-hook 的注入让提示词很长，撞上的概率只会
# 更高——20260726 现场即是如此：``frago agent send`` 报"会话还没就绪"，而屏幕上
# 整段提示词还留在输入框里没提交。所以确实需要"确认不了就补发"这条退路。
#
# 但落地判定只认一个判据：**提示词的尾段还在不在输入框里**（``_still_in_input_box``）。
# 会话库那边等的东西（认领 / 本轮用户消息）延迟随提示词长度浮动到几十秒，拿它当
# 落地判据就是把上面那个赌局原样搬进提交路径；而输入框是本地渲染，一按回车就清空。
#
# 这里唯一等的是"按键处理 + 输入框重绘"——与提示词长度、钩子耗时都无关的一小段，
# 是真正有界的。留 2 秒是因为立刻抓屏可能撞上尚未重绘的那一帧，误判成"还卡着"而
# 补发一个空回车（它会落进下一轮，把下一次 send 变成什么都不返回）。框一空立刻返回，
# NEVER 死等满窗。全部重试之后仍看得见残留也不抛不卡，留一条 debug 日志、照常进入
# 完成轮询（那边有超时兜底）。
_INPUT_SETTLE_WINDOW_S = 2.0
_ENTER_RETRIES = 2

# 输入框区域的行首框线。opencode 的输入框每一行都以 ``┃`` 起头，消息区不带它——
# 而提交成功之后提示词会原样回显进消息区，所以判"文本还在不在框里"只准看这些行，
# 看整屏会把回显当成"还卡着"，一路补发空回车。
_INPUT_BOX_LINE = re.compile(r"^\s*┃(.*)$")

# 提示词尾段取多少字符（去空白后）。取尾不取头：长提示词在输入框里只露出末尾几行，
# 光标也停在那头；32 字够长到不会撞上界面文案，又短到不会跨出可见区。
_TAIL_CHARS = 32


def _bound_session_id(session: TmuxAgentSession) -> str | None:
    """该会话对应的 opencode 原生会话 id；未认领时 None。

    ``native_session_id`` 为真表示调用方给的就是 opencode 原生 id，直接用，
    不查映射。
    """
    if session.native_session_id:
        return session.session_id
    return opencode_store.get_binding(session.session_id)


def _cold_start_prompt_and_dir(target_sid: str, ctx: LaunchCtx) -> str:
    """构造 OpenCode 冷启动直传后缀：``-p "<短指令>" <session.directory>``（末尾强制追加原生目录）。"""
    if ctx.initial_prompt is None:
        return ""
    recorded_dir = opencode_store.session_directory(target_sid)
    target_dir = (recorded_dir or "").strip()
    if not target_dir and ctx.cwd:
        target_dir = os.path.realpath(ctx.cwd)
    dir_part = f" {shlex.quote(target_dir)}" if target_dir else ""
    return f" -p {shlex.quote(ctx.initial_prompt)}{dir_part}"


def _launch(ctx: LaunchCtx) -> str:
    """启动命令。恢复已停会话前硬核验 ``opencode_store.session_exists``，缺失即抛 409 严禁静默裸起。

    - 携带 ``ctx.initial_prompt`` 时走第一梯队冷启动直传原型：
      ``opencode [--standalone] -s <ID> -p "<短指令>" <session.directory>``；
    - 末尾强制追加原生 SQLite 读出的原始 ``session.directory`` 根除跨目录双 location 竞态。
    """
    standalone = f" {_standalone_flag()}".rstrip()
    if ctx.native_session_id:
        if not opencode_store.session_exists(ctx.session_id):
            raise TmuxSendError(
                ctx.session_id,
                "原会话记录已不存在或无法读取，请新建任务继续。",
                error_kind="session_record_missing",
            )
        extra = _cold_start_prompt_and_dir(ctx.session_id, ctx)
        return f"opencode{standalone} -s {ctx.session_id}{extra}"
    bound = opencode_store.get_binding(ctx.session_id)
    if bound:
        if opencode_store.session_exists(bound):
            extra = _cold_start_prompt_and_dir(bound, ctx)
            return f"opencode{standalone} -s {bound}{extra}"
        if ctx.require_existing_session:
            raise TmuxSendError(
                ctx.session_id,
                "原会话记录已不存在或无法读取，请新建任务继续。",
                error_kind="session_record_missing",
            )
        opencode_store.drop_binding(ctx.session_id)
    elif ctx.require_existing_session:
        raise TmuxSendError(
            ctx.session_id,
            "原会话记录已不存在或无法读取，请新建任务继续。",
            error_kind="session_record_missing",
        )
    # 尚未认领过 / 非强恢复绑定已失效：裸起。会话行会在首轮提交那一刻由 opencode 自己建。
    return f"opencode{standalone}"


OPENCODE_COLD_START_CONFIRM_WINDOW_S: float = 20.0
OPENCODE_SINGLE_ENTER_OBSERVE_S: float = 2.1
_UNAVAILABLE_MODEL_RE = re.compile(r"\(unavailable\)|Model\s+unavailable", re.IGNORECASE)


def _is_bottom_bar_model_available(pane: str) -> bool:
    """条件 ①：底栏已就绪且消除 ``(unavailable)``，同时界面无 ``Model unavailable`` 告警。"""
    if not pane:
        return False
    plain = _ANSI_ESCAPE_RE.sub("", pane)
    if _UNAVAILABLE_MODEL_RE.search(plain) is not None:
        return False
    return _READY.matches(plain)


def _verify_resume_target_exists(ctx: LaunchCtx) -> bool:
    target_sid = ctx.session_id if ctx.native_session_id else opencode_store.get_binding(ctx.session_id)
    if not target_sid:
        return False
    return bool(opencode_store.session_exists(target_sid))


def _cold_start_baseline(session: TmuxAgentSession) -> tuple[int | None, Any, str | None] | None:
    sid = _bound_session_id(session)
    if not sid:
        return None
    user_cnt = opencode_store.user_message_count(sid)
    cursor = opencode_store.latest_cursor(sid)
    turn = opencode_store.latest_turn(sid)
    parent_id = turn.parent_id if turn is not None else None
    if user_cnt is None and cursor is None and parent_id is None:
        return None
    return (user_cnt, cursor, parent_id)


def _cold_start_advanced(
    _session: TmuxAgentSession,
    baseline: tuple[int | None, Any, str | None] | None,
    current: tuple[int | None, Any, str | None] | None,
) -> bool:
    if current is None:
        return False
    if baseline is None:
        return (current[0] or 0) > 0 or current[2] is not None
    base_u, base_cur, base_parent = baseline
    cur_u, cur_cur, cur_parent = current
    if base_u is not None and cur_u is not None:
        return cur_u > base_u
    if cur_parent is not None and cur_parent != base_parent:
        return True
    return cur_cur is not None and cur_cur != base_cur


def _opencode_cold_start_poll_hook(
    session: TmuxAgentSession,
    pane: str,
    baseline: Any,
    now: float,
    state: dict[str, Any],
) -> None:
    """OpenCode 2.6.3 第一梯队四条件唯一单键 Enter 确定性兜底状态机（全局至多发 1 次，零重发）。

    四条件缺一不可：
    1. 底栏消除 ``(unavailable)`` 且无 ``Model unavailable`` 告警；
    2. 底栏可用后静默观察满 ``OPENCODE_SINGLE_ENTER_OBSERVE_S``（2.1s）；
    3. 原生 SQLite 中该会话 ``user_count`` 增量仍为 ``0``；
    4. 输入框（``┃``）内仍保留预填短指令正文。
    """
    if state.get("enter_sent"):
        return

    # 条件 ①：底栏模型可用且无 Model unavailable 告警
    if not _is_bottom_bar_model_available(pane):
        state["bar_available_since"] = None
        return
    bar_since = state.get("bar_available_since")
    if bar_since is None:
        state["bar_available_since"] = now
        return

    # 条件 ②：底栏可用后静默观察满 ~2.1s
    if (now - float(bar_since)) < OPENCODE_SINGLE_ENTER_OBSERVE_S:
        return

    # 条件 ③：原生库 user_count 增量仍为 0（若已递增则属 native_auto，零补发）
    cur = _cold_start_baseline(session)
    if _cold_start_advanced(session, baseline, cur):
        state["path"] = "native_auto"
        return

    # 条件 ④：输入框 ┃ 内仍保留预填短指令正文
    prepared = str(state.get("prepared_prompt") or "")
    squeezed_prepared = "".join(prepared.split())
    tail = _tail_marker(prepared)
    box_text = _input_box_text(pane)
    if not box_text or not squeezed_prepared:
        return
    prefix_probe = squeezed_prepared[:24]
    if tail not in box_text and prefix_probe not in box_text:
        return

    # 四条件全部成立：发送全局唯一一次单键 Enter
    state["enter_sent"] = True
    state["path"] = "single_enter_kick"
    state["enter_sent_at"] = now
    session.send_keys("Enter")


_OPENCODE_COLD_START_SPEC = ColdStartSpec(
    confirm_window_s=OPENCODE_COLD_START_CONFIRM_WINDOW_S,
    supports_resume_delivery=True,
    supports_new_session_delivery=False,
    verify_resume_target_exists=_verify_resume_target_exists,
    transcript_baseline=_cold_start_baseline,
    has_transcript_advanced=_cold_start_advanced,
    missing_session_patterns=(r"Session\s+not\s+found",),
    unsupported_flag_patterns=(r"Unrecognized flag:",),
    startup_block_patterns=(
        r"invalid\s+api\s+key",
        r"api\s+key[^\n]{0,40}(?:invalid|expired)",
        r"not\s+logged\s+in",
        r"authentication\s+failed",
        r"please\s+(?:run\s*/?login|log\s*in|sign\s+in\s+to\s+continue)",
        _PERMISSION_TITLE,
    ),
    post_launch_poll_hook=_opencode_cold_start_poll_hook,
)


def _dismiss_update_modal(session: TmuxAgentSession) -> None:
    from frago.agent_driver.tmux_cmd import soft_interrupt_escape_delay_s

    esc_runner = None
    if not getattr(session, "_native_client", True):
        run_fn = getattr(session, "_run", None)
        if callable(run_fn):
            esc_runner = run_fn
    delay_s = soft_interrupt_escape_delay_s(runner=esc_runner)
    session.send_keys("Escape")
    session._sleep(delay_s)


def _poll_until(session: TmuxAgentSession, probe: Callable[[], bool], window_s: float) -> bool:
    """在时间窗内反复问 ``probe``，成立即刻返回 True；窗满仍不成立返回 False。

    按截止时间轮询而不是数拍数：拍数隐含"每拍耗时固定"的假设，抓一次屏的耗时并不
    固定。至少问一次，NEVER 因为窗口是 0 就一次都不问。
    """
    deadline = session._clock() + window_s
    while True:
        if probe():
            return True
        if session._clock() >= deadline:
            return False
        session._sleep(session._poll_interval_s)


_CLAIM_TICK_MISS: MutableMapping[TmuxAgentSession, int] = WeakKeyDictionary()


def _remember_claim_anchor(session: TmuxAgentSession, since_ms: int, prompt_tail: str) -> None:
    """记下认领的依据：起算点（首次提交前一刻，并与 tmux 创建时刻取较早者）与提示词尾段。

    只保留最早那个：会话行是**首轮**提交那一刻建的，锚点与尾段往后挪就再也罩不住它
    （尾段换成第二轮的，那条首轮用户消息里根本没有这几个字）。首轮认领失败时，第二轮
    沿用同一份依据仍认得到——同时将尾段写入会话级 ``@frago_claim_tail`` 支撑跨进程认领回退。
    """
    if session in _CLAIM_ANCHORS:
        return
    effective_since = since_ms
    created = session.created_at()
    if created is not None:
        effective_since = min(effective_since, int(created * 1000))
    _CLAIM_ANCHORS[session] = _ClaimAnchor(effective_since, prompt_tail)
    if prompt_tail and getattr(session, "_native_client", False):
        with contextlib.suppress(Exception):
            session._tmux("set-option", "-t", session.tmux_name, "@frago_claim_tail", prompt_tail)


def _claim_once(session: TmuxAgentSession) -> str | None:
    """认领动作本身：一次廉价尝试（单次只读查询，不轮询、不阻塞）。

    这是**副作用**，不是判定。返回值只是把刚落盘的那个 id 顺手递出来省一次读文件，
    NEVER 拿它当"本轮是否落地"的判据——认不到只说明会话行还没写进库，与那一次
    Enter 有没有落地毫不相干（历史教训见 ``_submit``）。

    已有身份（native / 已落盘绑定）时直接返回 None、一次库都不查：映射一旦建立就
    不再重认，重认会让两个会话的记录互串。整条路径全程吞异常——映射文件不可写、
    库被独占都只是"这次没认到"，NEVER 逸出去影响本轮。

    挑号与落盘 MUST 走 ``opencode_store.claim_and_bind`` 这一个动作（它自己带互斥）。
    分成"挑一次、再写一次"两次调用就是两场同时认领写成同一个编号的那条老路。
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
        if opencode_store.get_binding(session.session_id) is not None:
            return None
        anchor = _CLAIM_ANCHORS.get(session)
        if anchor is None:
            # 跨进程认领回退（如 frago agent start 与 frago agent send 分属不同进程）：
            # 回退读取 tmux #{session_created} 作为时间锚点 + @frago_claim_tail 尾段。
            created = session.created_at()
            if created is None:
                if poll_seq > 0:
                    with contextlib.suppress(TypeError):
                        _CLAIM_TICK_MISS[session] = poll_seq
                return None
            saved_tail = ""
            with contextlib.suppress(Exception):
                saved_tail = session._tmux(
                    "show-option", "-t", session.tmux_name, "-v", "@frago_claim_tail"
                ).strip()
            if not saved_tail:
                if poll_seq > 0:
                    with contextlib.suppress(TypeError):
                        _CLAIM_TICK_MISS[session] = poll_seq
                return None
            anchor = _ClaimAnchor(int(created * 1000), saved_tail)
            _CLAIM_ANCHORS[session] = anchor
        claimed = opencode_store.claim_and_bind(
            session.session_id, session.cwd, anchor.since_ms, anchor.prompt_tail
        )
        if not claimed:
            if poll_seq > 0:
                with contextlib.suppress(TypeError):
                    _CLAIM_TICK_MISS[session] = poll_seq
            return None
        with contextlib.suppress(TypeError):
            _CLAIM_TICK_MISS.pop(session, None)
    except Exception:
        logger.debug("opencode claim attempt raised", exc_info=True)
        return None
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
        agent_type="opencode",
        cwd=session.cwd,
        handle=session.session_id,
        origin=getattr(session, "origin", None),
    )
    # 认到真编号就把这个窗口改认它，与 codex 那一侧同一个理由：名字和真编号一致之后，
    # 常驻池重启时按名字能找到这个还活着的窗口并接管，不会另起一个去续接同一场会话。
    # 改不动只是名字留在原处，不阻断认领本身。
    if not session.rename_tmux(claimed):
        logger.debug(
            "opencode claimed %s for %s but could not rename %s",
            claimed,
            session.session_id,
            session.tmux_name,
        )
    _CLAIM_ANCHORS.pop(session, None)
    logger.debug("opencode claimed session %s for %s", claimed, session.session_id)
    return claimed


def _tail_marker(prompt: str) -> str:
    """提示词末尾的可判别尾段（去掉全部空白）。空提示词得到空串。

    去空白是因为输入框会按框宽折行，同一段文字在屏幕上被框线和换行切开，原样比对
    永远对不上。
    """
    return "".join(prompt.split())[-_TAIL_CHARS:]


def _input_box_text(pane: str) -> str:
    """把 pane 里输入框那几行拼成一条去空白的字符串（消息区的回显不算）。

    输入框是 pane 里**最靠下的那一段连续 ``┃`` 行**，其下只剩状态栏与底边。

    1.18 只用 ``┃`` 画输入框，消息区不带它，整屏全取等于只取输入框；2.0 起对话列
    也带上 ``┃`` 边框了（2026-10-09 实测），全取会把消息区里回显的提问一起算进来，
    于是"提示词还卡在框里"永远为真：``_submit`` 每轮都补发回车，多出来的那些落进
    下一轮，把下一条提示词顶乱。取最后一段连续的行，两版都对。
    """
    lines = pane.splitlines()
    run_start: int | None = None
    last_run_start: int | None = None
    for index, line in enumerate(lines):
        if _INPUT_BOX_LINE.match(line):
            if run_start is None:
                run_start = index
            last_run_start = run_start
        else:
            run_start = None
    if last_run_start is None:
        return ""
    parts: list[str] = []
    for line in lines[last_run_start:]:
        match = _INPUT_BOX_LINE.match(line)
        if not match:
            break
        parts.append(match.group(1))
    return "".join("".join(part.split()) for part in parts)


def _still_in_input_box(session: TmuxAgentSession, tail: str) -> bool:
    """提示词是否**确实**还卡在输入框里——补发 Enter 的唯一许可。

    补发的前提 MUST 是正面证据：只有在输入框区域里重新看见提示词的尾段才补发。
    看不见（框已空 / 抓屏失败 / 屏上根本找不到输入框）一律判为不该补发——那一刻
    最可能的真相是提交早就成功了，此时补发的 Enter 打在空输入框上，会变成一个空
    提交落进下一轮，把下一次 ``send`` 变成什么都不返回。20260726 现场即是如此：
    认领超窗被当成"回车没落地"，补发两次，下一轮空转。
    """
    if not tail:
        return False
    try:
        pane = session.capture_pane()
    except Exception:
        logger.debug("opencode input-box check could not capture pane", exc_info=True)
        return False
    return tail in _input_box_text(pane)


def _prompt_stuck_in_box(session: TmuxAgentSession, tail: str) -> bool:
    """给 TUI 重绘留出结算时间之后，提示词是否**确实**还卡在输入框里。

    这是补发 Enter 的唯一判据，也是本轮"提交是否落地"的唯一判据。框一空立刻返回
    False（已落地），NEVER 死等满窗；窗满仍看得见尾段才判 True。
    """
    return not _poll_until(
        session,
        lambda: not _still_in_input_box(session, tail),
        _INPUT_SETTLE_WINDOW_S,
    )


def _clear_input(session: TmuxAgentSession) -> bool:
    """发送 Ctrl-U 清空 opencode 输入框中的滞留草稿，避免残留文本污染下一轮。"""
    session.send_keys("C-u")
    with contextlib.suppress(Exception):
        return _input_box_text(session.capture_pane()) == ""
    return False


def _submit(session: TmuxAgentSession, prompt: str) -> None:
    pane_now = ""
    capture = getattr(session, "capture_pane", None)
    if callable(capture):
        with contextlib.suppress(Exception):
            pane_now = capture() or ""
    if is_terminal_busy(pane_now):
        sid = str(getattr(session, "session_id", None) or "")
        logger.warning(
            "opencode pane is busy (esc interrupt / spinner); refusing to type into input box (session=%s)",
            sid,
        )
        raise TmuxSendError(
            sid,
            f"opencode 会话终端正在执行前台生成，暂不可输入（session={sid}）",
            tmux_name=str(getattr(session, "tmux_name", "") or ""),
            tail=pane_now[-400:],
            error_kind="busy",
        )

    bound_sid = _bound_session_id(session)
    had_baseline = bool(bound_sid and opencode_store.latest_turn(bound_sid) is not None)
    # 认领的起算点 MUST 锚在提交动作之前：会话行是提交那一刻才建的，锚晚了会错过它。
    # 与起算点一起记下这份提示词的尾段——它是**唯一的认人依据**（会话行上没有任何
    # 东西能把"这一条就是我"连起来，见 opencode_store.claim_session）。存进
    # _CLAIM_ANCHORS 供本轮后续各处（完成探针）复用，认领因此不必在这里等。
    _remember_claim_anchor(session, int(time.time() * 1000), _tail_marker(prompt))
    session.send_text(prompt)
    # 严禁读屏未见原文整段补打（多行或超框宽折行/滚出可见区必然触发双发；同 codex 已清除的反模式）。
    # 单次 Enter 即提交；多敲一次会落进下一轮输入框，所以只在**确认文本还卡在输入框
    # 里**时才重发。判据只有这一个，与认领彻底解耦：认领等的是会话库，那边的延迟随
    # 提示词长度浮动到几十秒，掺进来就会把"库还没写完"误判成"回车没落地"，补发的空
    # 回车落进下一轮，下一次 send 什么都不返回（20260726 现场）。
    tail = _tail_marker(prompt)
    landed = False
    for attempt in range(1 + _ENTER_RETRIES):
        session.send_keys("Enter")
        if not _prompt_stuck_in_box(session, tail):
            landed = True
            break
        logger.debug(
            "opencode prompt still in input box after enter #%d; resending (session=%s)",
            attempt + 1,
            session.session_id,
        )
        if attempt < _ENTER_RETRIES:
            session._sleep(min(0.5 * (2**attempt), 2.0))
    # 顺手认一次领：短提示词的会话行这时往往已经写进库了，认到就省得等到探针那一拍。
    # 认不到什么也不做——整轮里每次完成探针都会再试，会话行几十秒后才出现也罩得住。
    _claim_once(session)
    if not landed:
        attempts = 1 + _ENTER_RETRIES
        if had_baseline:
            tail_pane = ""
            with contextlib.suppress(Exception):
                tail_pane = session.capture_pane()[-400:]
            with contextlib.suppress(Exception):
                _clear_input(session)
            logger.warning(
                "opencode submit unconfirmed after %d enters with baseline; "
                "cleared input box and aborting (session=%s, bound=%s)",
                attempts,
                session.session_id,
                bound_sid,
            )
            raise TmuxSendError(
                session.session_id,
                f"opencode 消息投喂未落地：已尝试 {attempts} 次回车，提示词仍滞留输入框"
                f"（session={bound_sid}），已清理输入框",
                tmux_name=getattr(session, "tmux_name", ""),
                attempts=attempts,
                tail=tail_pane,
                error_kind="submit_unconfirmed",
            )
        # 冷启动无基线且仍滞留时保持宽容路径，交给完成轮询的超时兜底。
        logger.debug(
            "opencode submit unconfirmed after %d enters; falling through to "
            "completion polling (session=%s)",
            attempts,
            session.session_id,
        )


# 本轮已终结、但带有报错或聚合正文为空。
# - 若消息信封带 ``error``（即便含 ``time.completed``），一律映射为 ``status="error"``；
# - 若无文本输出：仅当窗格明确命中 ``_NEEDS_INPUT`` 门（认证墙 / 权限确认等）时返 ``needs_input``，
#   其余空答异常一律返回 ``status="error"``，绝不折入 ``ok``。
_EMPTY_ANSWER_NOTE = (
    "本轮结束但没有任何输出，通常是鉴权失败、provider 拒绝或空答异常。\n"
    "请检查这条 profile 的密钥与认证方式（自定义端点里 OpenRouter 这类要求 "
    "Authorization: Bearer，密钥头不被接受），以及账户余额与模型可用性。"
)


def _completion_probe(session: TmuxAgentSession) -> CompletionVerdict | None:
    """权威完成探针：读 opencode 会话库判本轮是否答完 + 取终答；顺手认领。

    尚无绑定时先做**一次**廉价认领尝试再判。探针在整轮里被反复调用，认领因此获得
    "整轮"这么长的机会窗口——会话行 33 秒才出现也不要紧，出现之后的下一拍就认到、
    落盘、继续走权威判定，不必赌任何固定窗口。认不到就返回 None，由 driver 当帧
    退回屏幕信号，本轮照常跑完。

    完成判据在 ``opencode_store.latest_turn`` 里：本轮存在带完成时刻、且结束标记不是
    ``tool-calls`` 的助手消息。若终结消息携带 ``error``（即使含 ``time.completed``），
    直接返回 ``status="error"``；答完但一个字都没产出时，命中屏幕交互门返 ``needs_input``，
    否则返 ``status="error"``，NEVER 以成功姿态返回一个空字符串。
    """
    sid = _bound_session_id(session)
    if sid is None:
        sid = _claim_once(session)
    if sid is None:
        return None
    turn = opencode_store.latest_turn(sid)
    record_tok = getattr(session, "record_tick_transcript_token", None)
    if callable(record_tok):
        if turn is None:
            record_tok(("opencode", sid, None))
        else:
            record_tok(
                (
                    "opencode",
                    sid,
                    turn.parent_id,
                    turn.final_message_id,
                    bool(turn.done),
                    len(turn.text or ""),
                    turn.error,
                )
            )
    if turn is None:
        return None
    if turn.error:
        logger.warning(
            "opencode turn finished with error (session=%s, message=%s): %s",
            sid,
            turn.final_message_id,
            turn.error,
        )
        from frago.agent_driver.startup_readiness import classify_turn_error_verdict

        v_status, v_reason = classify_turn_error_verdict("opencode", turn.error)
        return CompletionVerdict(
            done=True,
            text=turn.error,
            marker=turn.final_message_id,
            status=v_status,
            reason_code=v_reason,
        )
    if not turn.done:
        return CompletionVerdict(done=False, text=None, marker=turn.final_message_id)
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
                marker=turn.final_message_id,
                status="needs_input",
            )
        logger.warning(
            "opencode turn finished with no output (session=%s, message=%s)",
            sid,
            turn.final_message_id,
        )
        return CompletionVerdict(
            done=True,
            text=_EMPTY_ANSWER_NOTE,
            marker=turn.final_message_id,
            status="error",
        )
    return CompletionVerdict(done=True, text=turn.text, marker=turn.final_message_id)


class OpencodeTranscriptSource:
    """opencode 的记录来源：会话库里的片段流（spec 20260725 Phase 2）。

    claude 那套"文件 + 字节偏移"在这里不成立，取增量靠片段游标
    ``(time_updated, part_id)``——opencode 先插空壳片段再把内容 UPDATE 进去，游标
    建在创建时间上只能看见空壳。代价是同一个片段会被反复取回，故本类自带一本
    ``_ledger``（随实例生命周期，不落盘）记"这个片段已经发过什么"：文本记已发长度、
    只发新追加的那一段，工具记调用与结果两条各自发没发过。

    片段翻成 ``ParsedRecord`` 的规则：

    - assistant 的 ``text`` 片段 → 一条文本记录（内容是相对上次的增量）；
    - ``synthetic`` 为真的 ``text`` 片段 → **丢弃**。那是 opencode 自己注入的编辑器
      上下文（实测只挂在 user 消息上，这里防御性地一并过滤），不是答案，混进流里
      等于把注入回显重新捡回来；
    - ``tool`` 片段 → 一条带 ``tool_calls`` 的记录；该片段已进完成态时再追一条带
      ``tool_results`` 的记录，前端因此能先亮出"在调什么"再补上结果；
    - ``reasoning`` / ``step-start`` / ``step-finish`` / 其他 → 丢弃。

    未认领会话 id 时 ``poll_once`` 返回空列表——上层轮询循环据
    ``native_session_id is None`` 退避，认领成功后自然接上。
    """

    def __init__(self, session: TmuxAgentSession) -> None:
        self._session = session
        self._cursor: opencode_store.PartCursor | None = None
        self._ledger = _PartLedger()
        self._adapter: Any | None = None
        self._adapter_resolved = False

    @property
    def native_session_id(self) -> str | None:
        return _bound_session_id(self._session)

    def progress_token(self) -> tuple[object, ...] | None:
        """公共进度指纹接口：优先复用同拍 completion_probe 缓存，消除每拍重复 SQLite 查询。"""
        get_tok = getattr(self._session, "get_tick_transcript_token", None)
        if callable(get_tok):
            hit, token = get_tok()
            if hit:
                return token
        sid = self.native_session_id
        if sid is None:
            return None
        cursor = opencode_store.latest_cursor(sid)
        return ("opencode-cursor", sid, cursor) if cursor is not None else None

    def _get_adapter(self) -> Any | None:
        """解析交给 ``session.monitor`` 的 opencode adapter，本类只做形状归一化。"""
        if self._adapter_resolved:
            return self._adapter
        self._adapter_resolved = True
        from frago.session.models import AgentType
        from frago.session.monitor import get_adapter

        self._adapter = get_adapter(AgentType.OPENCODE)
        return self._adapter

    def seek_to_end(self) -> None:
        """锚基线：把游标推到该会话当前最末一个片段。

        尚未认领会话 id 时什么也不做——此时会话行还不存在（首轮提交那一刻才建），
        没有历史可跳过。NEVER 在这里"等认领成功再锚"：那会把首轮的答案一起跳掉。

        基线锚的是**更新时间**：历史片段只要不再被改写就不会回流。万一 opencode
        回头更新了一条老片段（例如补写 usage），簿记里没有它的记账，会把它当新内容
        发一次——这个取舍可以接受，比漏掉正在流式写入的正文安全。
        """
        sid = self.native_session_id
        if sid is None:
            return
        self._cursor = opencode_store.latest_cursor(sid)
        # 基线那一刻的片段会被 ``>=`` 再取回一次，先空转一拍把它们记进账本，
        # 否则续接既有会话时最末那条历史会当新内容重播一遍。
        items, self._cursor = opencode_store.parts_since(sid, self._cursor)
        for item in items:
            _normalize_part(item, sid, self._ledger)

    def poll_once(self) -> list[ParsedRecord]:
        """取自上次以来的新增片段并翻成记录。未认领 / 读失败时空列表，NEVER 抛。"""
        sid = self.native_session_id
        if sid is None:
            return []
        adapter = self._get_adapter()
        if adapter is None:
            return []
        items, self._cursor = opencode_store.parts_since(sid, self._cursor)
        records: list[ParsedRecord] = []
        for item in items:
            for payload in _normalize_part(item, sid, self._ledger):
                try:
                    record = adapter.parse_record(payload)
                except Exception:
                    logger.debug("opencode adapter.parse_record raised", exc_info=True)
                    continue
                if record is not None:
                    records.append(record)
        return records


class _PartLedger:
    """ "这个片段已经发过什么"的账本。游标改按更新时间取增量后的重复抑制器。

    只活在来源实例的生命周期里，不落盘——重启后重新锚基线，本来就不该续用旧账。
    """

    def __init__(self) -> None:
        self._text: dict[str, str] = {}
        self._text_seq: dict[str, int] = {}
        self._tool_call: set[str] = set()
        self._tool_result: set[str] = set()

    def text_delta(self, part_id: str, text: str) -> tuple[str, int]:
        """这次该发的那一段文本，以及它是这个片段的第几次投递；没有新内容时文本为空。

        opencode 流式写入是往后追加，故常态下只发"当前文本减去已发部分"。若当前文本
        比记录的短、或前缀对不上（那是重写而不是追加），整段重发并刷新记录——宁可
        前端看见一次重复，也不能把改写后的正文吞掉。

        次序号用来给每段增量配一个互不相同的 uuid：同一片段发多条记录时 uuid 撞了，
        前端按 uuid 去重会把后面的段吃掉。
        """
        sent = self._text.get(part_id, "")
        if text == sent:
            return "", 0
        delta = text[len(sent) :] if text.startswith(sent) else text
        self._text[part_id] = text
        seq = self._text_seq.get(part_id, 0)
        self._text_seq[part_id] = seq + 1
        return delta, seq

    def claim_tool_call(self, part_id: str) -> bool:
        """调用事件是否轮到这次发（第一次看见时为真）。"""
        if part_id in self._tool_call:
            return False
        self._tool_call.add(part_id)
        return True

    def claim_tool_result(self, part_id: str) -> bool:
        """结果事件是否轮到这次发（首次进完成态时为真）。"""
        if part_id in self._tool_result:
            return False
        self._tool_result.add(part_id)
        return True


def _normalize_part(
    item: dict[str, Any], session_id: str, ledger: _PartLedger
) -> list[dict[str, Any]]:
    """把一个片段翻成 0~2 份归一化记录字典（adapter 的入参形状）。

    翻译规则本身住在 ``session.opencode_store``——归档同步要按同一套规则读同一个库，
    而 ``session/`` 不许依赖 ``agent_driver/``，所以规则只能落在下层。这里加的是
    **流式特有的那一层**：同一个片段会被游标反复取回，账本决定这次该发什么。
    """
    part_id = item["part_id"]
    records: list[dict[str, Any]] = []
    for kind, payload in opencode_store.part_payloads(item, session_id):
        if kind == opencode_store.PART_TEXT:
            # 流式常态是往后追加，只发相对上次的增量；uuid 带上次序号，否则同一片段
            # 的多段增量 uuid 撞车，前端按 uuid 去重会把后面的段吃掉。
            delta, seq = ledger.text_delta(part_id, payload["content"])
            if not delta:
                continue
            uuid = part_id if seq == 0 else f"{part_id}:{seq}"
            records.append({**payload, "uuid": uuid, "content": delta})
        elif kind == opencode_store.PART_TOOL_CALL:
            if ledger.claim_tool_call(part_id):
                records.append(payload)
        elif kind == opencode_store.PART_TOOL_RESULT:
            if ledger.claim_tool_result(part_id):
                records.append(payload)
    return records


def _transcript_source(session: TmuxAgentSession) -> OpencodeTranscriptSource:
    return OpencodeTranscriptSource(session)


# frago 注入的 provider 键。取一个不会与用户自己配置撞名的名字：注入配置与用户全局
# 配置是**合并**关系（实测确认），撞名会静默改写用户的 provider 定义。
_FRAGO_PROVIDER = "frago-profile"

# 权限放行：claude 的 ``--dangerously-skip-permissions`` 在 opencode 没有等价启动
# 开关，只能经会话级配置声明。不放行的话，无人值守时第一次写文件 / 跑命令就会弹
# 权限询问，本轮永不返回。放行只作用于这一个 tmux 会话（环境变量作用域），用户的
# ``~/.config/opencode/opencode.json`` 一个字不改。
#
# ``external_directory`` 是第四类，容易漏：工作目录之外的读写单独走这一档。agent
# 的 cwd 是被驱动的那个仓库，而产出常落在 ``~/.frago`` 下（recipe、data、viewer），
# 不放行就在第一次碰配方目录时弹框卡死。它的值是 glob → 决策的映射，不是裸字符串。
_PERMISSION_ALLOW = {
    "edit": "allow",
    "bash": "allow",
    "webfetch": "allow",
    "opencode_api": "allow",
    "external_directory": {"*": "allow"},
}


# 端点地址的版本段：同一条 profile 事实，两个内核的补全约定不同，差异由翻译层消化。
#   claude  自己补 ``/v1/messages``，所以 profile 里存的是**不带**版本段的地址；
#   opencode 用的 ``@ai-sdk/anthropic`` 只补 ``/messages``，同一个地址就少了 ``/v1``。
# 少这一段不会报错：实测 ``https://openrouter.ai/api/messages`` 两种认证头都返回
# 200，正文却是官网 HTML 页面，opencode 解析不出任何内容——会话库里那条助手消息
# token 全 0、成本 0、结束标记 unknown、正文为空，日志里一行错误都没有。补上版本段
# 后 ``https://openrouter.ai/api/v1/messages`` 才是正常的 Anthropic 响应。
# claude 侧的地址 NEVER 动：它的约定就是不带版本段，补了会把现在正常的配置弄坏。
_VERSION_SEGMENT = re.compile(r"^v\d+", re.IGNORECASE)


def _with_version_segment(url: str) -> str:
    """把端点地址补成带版本段的形式：末尾已是版本段就原样用，否则补一个 ``/v1``。

    预设端点（如 deepseek 的 ``.../anthropic``）补完是 ``.../anthropic/v1``，正是
    claude 一直在用的有效地址，故安全；自定义端点 ``https://openrouter.ai/api``
    补完是实测可用的 ``https://openrouter.ai/api/v1``。尾斜杠先剥掉，避免补出
    ``.../v1//v1`` 或漏判已带版本段的 ``.../v1/``。
    """
    trimmed = url.rstrip("/")
    last_segment = trimmed.rsplit("/", 1)[-1]
    if _VERSION_SEGMENT.match(last_segment):
        return trimmed
    return f"{trimmed}/v1"


def _base_config() -> dict[str, Any]:
    """注入配置的基线：权限放行 + 从源头关闭更新检查弹窗（D3 Tier A，零改动全局配置）。"""
    return {"permission": dict(_PERMISSION_ALLOW), "autoupdate": False}


def _session_env(ctx: LaunchCtx) -> dict[str, str]:
    """opencode 起会话的基线环境变量：权限放行 + 源头关闭更新弹窗 + 原生模型覆盖（若 ctx.model 非空）。

    ``profile_env`` 产出同一个变量，由调用方注入后天然覆盖这份基线，故那边 MUST
    自己也带上权限放行与更新静音，NEVER 依赖合并。
    """
    config = _base_config()
    model = (ctx.model or "").strip()
    if model and "OPENCODE_CONFIG_CONTENT" not in (ctx.env or {}):
        config["model"] = model
    return {
        "OPENCODE_CONFIG_CONTENT": json.dumps(config),
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }


def _standalone_flag() -> str:
    """本机这份 opencode 要不要加 ``--standalone``；不知道时返回空串。

    2.0 起 opencode 把服务端从 TUI 里拆出来做成一个**常驻**进程（``opencode serve
    --service``，客户端经全局状态目录里的描述符找到它），而它只在启动那一刻读一次
    配置：之后连上来的会话哪怕带着自己的 profile，看到的仍是先来的那个会话的配置。
    2026-10-09 实测——用 ``--use-profile 火山-GLM5.3`` 起的会话，页脚里显示的却是上一
    场的 ``deepseek-flash``（屏幕、日志都没有任何提示）。它还不随 TUI 退出而退出，
    也没有空闲自停，单进程实测占用三百多兆。

    ``--standalone`` 让这场会话用自己的私有服务端（stdio 管道、随机端口，随 TUI 一起
    生灭），注入的配置当场生效，也不再往机器上留常驻进程。与共享服务端一样，会话
    记录照旧写进同一个库（``~/.local/share/opencode/opencode.db``），认领与完成探针
    不受影响。

    这是 2.0 才有的开关：1.x 没有这层服务，配置本来就逐会话生效，也认不得这个参数。
    故先问一句这份二进制支不支持，认不出来就不加——NEVER 为了修 2.0 的毛病，把 1.x
    用户拦在一个它没有的开关上。探测结果按可执行文件路径缓存：版本不会在一次进程的
    生命周期里变，而每场会话都起个子进程问一遍纯属浪费。
    """
    executable = find_agent_cli("opencode")
    if not executable:
        return ""
    if executable in _STANDALONE_SUPPORT:
        return "--standalone" if _STANDALONE_SUPPORT[executable] else ""
    supported = False
    with contextlib.suppress(Exception):
        probe = subprocess.run(
            [executable, "--help"],
            capture_output=True,
            timeout=_STANDALONE_PROBE_TIMEOUT_S,
            check=False,
        )
        supported = b"--standalone" in probe.stdout
    _STANDALONE_SUPPORT[executable] = supported
    return "--standalone" if supported else ""


# ``--standalone`` 的探测结果，键是可执行文件路径。见 ``_standalone_flag``。
_STANDALONE_SUPPORT: dict[str, bool] = {}

# 探测 ``--help`` 的等待上限（秒）。它只打印一段用法，正常是毫秒级；给上限只为让
# 一次卡住的探测不至于把开会话拖住——问不出来就当不支持，退回裸启动。
_STANDALONE_PROBE_TIMEOUT_S = 10.0


def _provider_definition(profile: APIProfile) -> dict[str, Any]:
    """一条 profile 对应的 opencode provider 定义。

    provider 用 Anthropic 兼容的 SDK（profile 的端点本就是 Anthropic 协议端点），
    ``baseURL`` / ``apiKey`` 进 ``options``；地址先过 ``_with_version_segment`` 补出
    版本段，因为这个 SDK 只补 ``/messages``，不像 claude 那样自带 ``/v1``——同一份
    profile 事实，两个内核各按自己的约定补全，差异在这一层消化；认证头的选择走
    ``resolve_auth_style`` 这个公共出口——判定为授权头时额外在 ``options.headers``
    里放 ``Authorization: Bearer <key>``，密钥头端点则不放（SDK 自己发 ``x-api-key``）。
    """
    from frago.init.configurator import (
        AUTH_STYLE_AUTH_TOKEN,
        PRESET_ENDPOINTS,
        resolve_auth_style,
    )

    base_url = profile.url
    if not base_url:
        preset = PRESET_ENDPOINTS.get(profile.endpoint_type, {})
        base_url = preset.get("ANTHROPIC_BASE_URL")

    options: dict[str, Any] = {"apiKey": profile.api_key}
    if base_url:
        options["baseURL"] = _with_version_segment(base_url)
    # 密钥与端点 URL 一并交给公共出口：自定义端点没有预设声明可查，认证方式靠
    # 密钥前缀 / 主机名这两类结构化依据推断（OpenRouter 只认授权头，漏判就是零产出）。
    auth_style = resolve_auth_style(profile.endpoint_type, api_key=profile.api_key, url=base_url)
    if auth_style == AUTH_STYLE_AUTH_TOKEN:
        options["headers"] = {"Authorization": f"Bearer {profile.api_key}"}

    # provider 里必须逐个声明会被引用的模型：只给 npm/options 而不给 models，
    # opencode 解析不出 `frago-profile/<模型名>`，会**静默回退**到用户自己配的
    # provider（模型名相同时页脚都看不出异常）。引用与声明 MUST 配套。
    # opencode derives its auto-compact point from the model's declared context
    # minus a reserve for the reply (20k by default). Declaring the real window
    # is therefore enough: compaction starts as the session approaches it, and
    # rewriting the reserve would only squeeze the output budget.
    model_entry: dict[str, Any] = (
        {"limit": {"context": profile.context_window}}
        if profile.context_window
        else {}
    )
    models: dict[str, dict[str, Any]] = {}
    if profile.default_model:
        models[profile.default_model] = dict(model_entry)
    if profile.haiku_model:
        models[profile.haiku_model] = dict(model_entry)

    provider: dict[str, Any] = {
        "npm": "@ai-sdk/anthropic",
        "options": options,
    }
    if models:
        provider["models"] = models
    return provider


def _model_selection(profile: APIProfile) -> dict[str, str]:
    """profile 的模型档位 → opencode 的模型选择键。

    只映射两档：主模型 → 顶层 ``model``，快模型 → ``small_model``。profile 的中档
    （sonnet）模型 **不映射**——那是 claude 的三档分层策略，opencode 没有这个概念
    （spec 已定）。profile 没有主模型时不产出 ``model``，只提供 provider，模型仍听
    opencode 自己的配置。
    """
    selection: dict[str, str] = {}
    if profile.default_model:
        selection["model"] = f"{_FRAGO_PROVIDER}/{profile.default_model}"
    if profile.haiku_model:
        selection["small_model"] = f"{_FRAGO_PROVIDER}/{profile.haiku_model}"
    return selection


def _profile_env(profile: APIProfile) -> dict[str, str]:
    """把一条 profile 翻成 opencode 的**会话级**注入配置。

    只影响 frago 起的这一个 tmux 会话，用户的 ``~/.config/opencode/opencode.json``
    一个字不改；要改那份常驻配置是"激活"，走 ``_profile_apply``。

    权限放行与更新静音必须自带：本函数的产出会覆盖 ``session_env`` 的同名变量。
    """
    config = _base_config()
    config["provider"] = {_FRAGO_PROVIDER: _provider_definition(profile)}
    config.update(_model_selection(profile))
    return {
        "OPENCODE_CONFIG_CONTENT": json.dumps(config),
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }


def _config_path() -> Path:
    """opencode 的全局配置文件。"""
    from frago.init.opencode_plugin import get_opencode_config_dir

    return get_opencode_config_dir() / "opencode.json"


def _read_config() -> dict[str, Any]:
    """读全局配置；文件不存在或读不动都当空配置。

    读不动就报错的话，一个手写坏了的 opencode.json 会让人连 profile 都激活不了；
    当空配置处理最多是覆盖掉一份本来就无效的文件，而那份文件此刻也没在生效。
    """
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_config(config: dict[str, Any]) -> None:
    from frago.file_guard import atomic_write_text

    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        save_lkg=False,
    )


def _user_owned(value: Any) -> Any:
    """把 frago 自己写进去的模型选择判为"没有原值"。

    重复激活时，配置里的"原值"很可能已经是上一次激活留下的 ``frago-profile/...``。
    把它当原值备份下来，取消激活就会把用户还原到一个指向已被删除的 provider 的模型
    上——opencode 启动即报模型不存在。
    """
    if isinstance(value, str) and value.startswith(f"{_FRAGO_PROVIDER}/"):
        return None
    return value


def _profile_apply(profile: APIProfile) -> None:
    """激活到 opencode：把这条 profile 写进它的全局 ``opencode.json``。

    与会话注入同一套翻译（provider 定义 + 模型选择），区别只是落点——这份配置人自己
    敲 ``opencode`` 起的会话也会读到。

    写的是**合并**：只动 ``provider`` 里 frago 自己那一格和两个模型选择键，用户配的
    其它 provider、MCP、LSP 设置一个不碰。被盖掉的模型选择先备份，取消激活时还原。

    权限放行 NEVER 写进来：那是 frago 替无人值守的 worker 做的取舍，写进用户的全局
    配置等于替他把 opencode 的权限确认永久关掉——他下次自己敲 opencode 改文件、跑
    命令都不会再被问一句。
    """
    from frago.init import profile_target_backup

    config = _read_config()
    profile_target_backup.remember(
        "opencode",
        {
            "model": _user_owned(config.get("model")),
            "small_model": _user_owned(config.get("small_model")),
        },
    )

    providers = config.get("provider")
    if not isinstance(providers, dict):
        providers = {}
    providers[_FRAGO_PROVIDER] = _provider_definition(profile)
    config["provider"] = providers
    config.update(_model_selection(profile))
    _write_config(config)


def _profile_revert() -> None:
    """取消激活：摘掉 frago 那格 provider，把模型选择还原成接管前的样子。

    只摘 ``frago-profile``，用户自己的 provider 原样留下。模型选择有备份就抄回去，
    没有备份（备份文件被删了之类）就只在它确实指着 frago 的 provider 时删掉——留着
    一个指向已删除 provider 的模型名，opencode 下次启动就报错。
    """
    from frago.init import profile_target_backup

    if not _config_path().exists():
        profile_target_backup.take("opencode")
        return

    config = _read_config()
    providers = config.get("provider")
    if isinstance(providers, dict):
        providers.pop(_FRAGO_PROVIDER, None)
        if providers:
            config["provider"] = providers
        else:
            config.pop("provider", None)

    restored = profile_target_backup.take("opencode") or {}
    for key in ("model", "small_model"):
        previous = restored.get(key)
        if previous:
            config[key] = previous
        elif _user_owned(config.get(key)) is None:
            config.pop(key, None)
    _write_config(config)


def _native_model_apply(model: str | None) -> None:
    """原生登录态下仅更新 ``~/.config/opencode/opencode.json`` 顶层 ``model`` 键。

    严禁触碰 ``provider`` 等其余键。
    """
    config = _read_config()
    cleaned = (model or "").strip()
    if cleaned:
        config["model"] = cleaned
    else:
        config.pop("model", None)
    _write_config(config)


def _read_native_model() -> str | None:
    """只读探测 ``~/.config/opencode/opencode.json`` 顶层原生 ``model`` 值。"""
    config = _read_config()
    raw = _user_owned(config.get("model"))
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _list_native_models() -> list[dict[str, str]]:
    """执行 ``opencode models``（超时 5s），区分超时/非零退出/空输出记录诊断并降级读取本地 ``opencode.json``。"""
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    executable = find_agent_cli("opencode") or "opencode"
    try:
        proc = subprocess.run(
            [executable, "models"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            raw_err = " ".join((proc.stderr or "").split()).strip()
            safe_err = raw_err[:240]
            if safe_err:
                try:
                    from frago.security.redaction import redact_string

                    safe_err = redact_string(safe_err)[:240]
                except Exception:
                    pass
            logger.warning(
                "opencode models exited with rc=%s (stderr=%s), falling back to local config",
                proc.returncode,
                safe_err or "<empty>",
            )
        elif not (proc.stdout or "").strip():
            logger.info("opencode models returned empty stdout, falling back to local config")
        else:
            for line in proc.stdout.splitlines():
                candidate = line.strip().split()[0] if line.strip() else ""
                if "/" in candidate and not candidate.startswith(f"{_FRAGO_PROVIDER}/"):
                    if candidate not in seen:
                        seen.add(candidate)
                        items.append({"id": candidate, "label": candidate})
            if not items:
                logger.info(
                    "opencode models stdout had no selectable provider/model entries, falling back to local config"
                )
    except subprocess.TimeoutExpired:
        logger.warning("opencode models timed out after 5s, falling back to local config")
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "opencode models failed (%s), falling back to local config",
            type(exc).__name__,
        )

    if items:
        return items

    config = _read_config()
    providers = config.get("provider")
    if isinstance(providers, dict):
        for prov_name, prov_cfg in providers.items():
            if prov_name == _FRAGO_PROVIDER or not isinstance(prov_cfg, dict):
                continue
            models = prov_cfg.get("models")
            if isinstance(models, dict):
                for model_key, model_meta in models.items():
                    mid = f"{prov_name}/{model_key}"
                    if mid in seen:
                        continue
                    seen.add(mid)
                    label = mid
                    if isinstance(model_meta, dict) and isinstance(model_meta.get("name"), str):
                        label = f"{model_meta['name'].strip()} ({mid})"
                    items.append({"id": mid, "label": label})
    return items


def _extract(delta: str) -> str:
    lines = [ln for ln in delta.splitlines() if not _CHROME_LINE.match(ln)]
    return "\n".join(ln.strip() for ln in lines).strip()


def _probe_readiness(_ctx: LaunchCtx) -> dict[str, Any]:
    """100% 纯只读探测 OpenCode 启动前置就绪态（零磁盘写入、零网络请求）。"""
    located = find_agent_cli("opencode")
    installed = bool(located)

    prerequisites: list[dict[str, Any]] = [
        {
            "kind": "binary_installed",
            "satisfied": installed,
            "tier": "fail_fast_human_required",
            "detail": "已检测到 opencode CLI" if installed else "未检测到 opencode CLI",
            **({} if installed else {"reason_code": "kernel_unavailable"}),
        },
        {
            "kind": "permission_mode_bypassed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "会话级 OPENCODE_CONFIG_CONTENT 放行 edit/bash/webfetch/opencode_api/external_directory",
        },
        {
            "kind": "update_modal_suppressed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "会话级 OPENCODE_DISABLE_AUTOUPDATE=1 + autoupdate=false 从源头静音更新弹窗（并保就绪前 Esc 兜底）",
        },
    ]

    return {
        "kernel": "opencode",
        "display_name": "opencode",
        "status": "ready" if installed else "kernel_missing",
        "installed": installed,
        "binary_path": located,
        "prerequisites": prerequisites,
        "blocking_reasons": [] if installed else ["kernel_unavailable"],
        "auto_prepare_actions": [],
        "telemetry_enabled": False,
    }


_OPENCODE_STARTUP_READINESS_SPEC = StartupReadinessSpec(
    probe_readiness=_probe_readiness,
    prepare_env_and_flags=lambda _ctx: {"OPENCODE_DISABLE_AUTOUPDATE": "1"},
    prepare_config_seed=None,
    pre_ready_modal_handlers=(
        PreReadyModalHandler(
            name="dismiss-update-modal",
            trigger=_UPDATE_MODAL,
            action=_dismiss_update_modal,
            max_attempts=2,
        ),
    ),
    startup_blocker_rules=(
        StartupBlockerRule(
            name="opencode-session-missing",
            reason_code="startup_session_missing",
            pattern=r"Session\s+not\s+found",
            streak_required=1,
            remediation_hint="原会话记录不存在，请新建会话继续。",
        ),
        StartupBlockerRule(
            name="opencode-permission-modal",
            reason_code="startup_modal_blocked",
            pattern=_PERMISSION_TITLE,
            streak_required=2,
            remediation_hint="请查看终端权限确认提示或检查 OpenCode 权限配置后重试。",
        ),
        StartupBlockerRule(
            name="opencode-provider-onboarding",
            reason_code="startup_onboarding_required",
            pattern=r"Select\s+(?:a\s+)?provider|Connect\s+a\s+provider|No\s+providers?\s+configured",
            streak_required=2,
            remediation_hint="当前未配置可用模型或 Provider，请先完成模型配置后重试。",
        ),
        StartupBlockerRule(
            name="opencode-model-unavailable",
            reason_code="startup_onboarding_required",
            pattern=r"Model\s+unavailable",
            streak_required=6,
            remediation_hint="当前未配置可用模型或 Provider，请先完成模型配置后重试。",
        ),
        StartupBlockerRule(
            name="opencode-quota-billing",
            reason_code="startup_quota_or_billing_blocked",
            pattern=r"credit\s+balance\s+is\s+too\s+low|insufficient\s+(?:credit|balance|quota)|quota\s+exceeded",
            streak_required=2,
            remediation_hint="请检查套餐额度或切换可用模型连接后重试。",
        ),
        StartupBlockerRule(
            name="opencode-auth-wall",
            reason_code="startup_auth_required",
            pattern=(
                r"not\s+logged\s+in|invalid\s+api\s+key|api\s+key[^\n]{0,40}(?:invalid|expired)"
                r"|authentication\s+failed|please\s+(?:run\s*/?login|log\s*in|sign\s+in)"
            ),
            streak_required=2,
            remediation_hint="请先完成 OpenCode 鉴权配置或检查连接凭据后重试。",
        ),
    ),
)


register_driver(
    AgentDriver(
        agent_type="opencode",
        launch_command=_launch,
        display_name="opencode",
        locate=lambda: find_agent_cli("opencode"),
        # 编号由 opencode 自己分配，而且要等首轮提交落库之后才认得到（见 _claim_once）。
        # 页面新建一场 opencode 会话时，编号得等认领。
        accepts_session_id=False,
        ready_signal=_READY,
        submit=_submit,
        clear_input=_clear_input,
        done_signal=_DONE,
        extract=_extract,
        is_busy=is_terminal_busy,
        needs_input_signal=_NEEDS_INPUT,
        completion_probe=_completion_probe,
        # attached 流式据此读会话库的片段增量（spec 20260725 Phase 2）。
        transcript_source=_transcript_source,
        # 起会话的基线：权限放行（spec 20260725 Phase 4）。
        session_env=_session_env,
        # profile → provider 定义 + 模型选择（同上）。
        profile_env=_profile_env,
        # 激活 → 写进 ~/.config/opencode/opencode.json，人自己起的 opencode 也跟着走。
        profile_apply=_profile_apply,
        profile_revert=_profile_revert,
        native_model_apply=_native_model_apply,
        list_native_models=_list_native_models,
        read_native_model=_read_native_model,
        profile_mode="file_and_env",
        cold_start_spec=_OPENCODE_COLD_START_SPEC,
        startup_readiness=_OPENCODE_STARTUP_READINESS_SPEC,
        exception_handlers=[
            ExceptionHandler(
                name="dismiss-update-modal",
                trigger=_UPDATE_MODAL,
                action=_dismiss_update_modal,
            ),
        ],
    )
)
