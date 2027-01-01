"""tmux 驱动主路径 —— 统一、零 agent 分支。

封装 tmux 三件套（new-session / send-keys / capture-pane）与通用原语
"发送前抓 pane 快照 → send-keys → 轮询到 done_signal → 抓全 scrollback → 取 delta"。
主路径只管"取增量"这件通用的事，driver 管"判完成 + 清 chrome"这件 agent 特异的事。

NEVER 在本文件出现 ``if agent == "claude"``；一切 agent 差异经 AgentDriver 注入。
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import math
import os
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from frago.agent_driver.driver import (
    AgentDriver,
    ColdStartSpec,
    CompletionVerdict,
    LaunchCtx,
    load_driver,
)
from frago.agent_driver.pane_lock import pane_write_lock
from frago.agent_driver.prompt_carrier import prepare_cold_start_prompt
from frago.agent_driver.tmux_cmd import (
    assert_tmux_allowed,
    build_tmux_argv,
    detect_tmux_version,
    supports_new_session_env,
    tmux_command_timeout_s,
)
from frago.compat import strip_windows_drive_leading_slash
from frago.env_registry import proxy_env_names, tmux_isolation_path_env

if TYPE_CHECKING:
    from frago.session.models import SessionSource

logger = logging.getLogger(__name__)

# 注入点：测试以 fake runner 替换真实 tmux 调用，单测不拉真实 tmux。
TmuxRunner = Callable[[list[str]], str]

# 是否跑在原生 Windows 上（WSL 里是 Linux，不在此列）。与 compat.py 的判法一致，
# 集中成模块级常量供测试 monkeypatch。
_WINDOWS = platform.system() == "Windows"

# win32 tmux 移植版（winget arndawg.tmux-windows，实测 3.6a-win32）把 pane 前台进程名
# 报成**被空格截断的可执行路径**（bash 报 ``C:\Program``，来自
# ``C:\Program Files\Git\usr\bin\bash.exe``）。凡长得像路径的值都认不出本体，见
# :func:`TmuxAgentSession.has_live_agent`。
_PATH_LIKE_COMMAND = re.compile(r"[\\/]|^[A-Za-z]:")

# 出网代理设置：起会话时按会话注入（见 open()），不依赖 tmux server 的继承环境。
# 从 frago.env_registry 派生（单一权威真源），保留 _PROXY_ENV_NAMES 供 coreagent_pane_host 复用。
_PROXY_ENV_NAMES = proxy_env_names()

# 隔离路径设置：起会话时显式透传给子窗格（调用方显式 env 优先），避免子 CLI 进程
# 继承宿主机 tmux server 的默认家目录 / 会话库（2026-12-23 单测穿透事故防线）。
_ISOLATION_PATH_ENV_NAMES = tmux_isolation_path_env()

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_KERNEL_ERROR_LINE_RE = re.compile(
    r"(?i)\b(?:error|failed|failure|eligibility|eof|unauthorized|forbidden|quota|"
    r"rate[\s_-]?limit|denied|rejected|refused|exception|traceback|invalid[\s_-]?model|"
    r"connection\s+reset|timed?\s*out)\b"
)
DEFAULT_TURN_NO_WORK_GRACE_S = 180.0
DEFAULT_NEEDS_INPUT_CONFIRM_POLLS = 3
DEFAULT_NEEDS_INPUT_TRANSCRIPT_QUIET_S = 1.5


def _turn_no_work_grace_s() -> float:
    raw = os.environ.get("FRAGO_TURN_NO_WORK_GRACE_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_TURN_NO_WORK_GRACE_S


def _needs_input_confirm_polls() -> int:
    raw = os.environ.get("FRAGO_NEEDS_INPUT_CONFIRM_POLLS", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 1:
                return val
        except ValueError:
            pass
    return DEFAULT_NEEDS_INPUT_CONFIRM_POLLS


def _needs_input_transcript_quiet_s() -> float:
    raw = os.environ.get("FRAGO_NEEDS_INPUT_TRANSCRIPT_QUIET_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_NEEDS_INPUT_TRANSCRIPT_QUIET_S


def kernel_error_excerpt(pane: str, *, max_lines: int = 2, max_chars: int = 240) -> str:
    """从末屏文本中提取内核打出的最后若干行强语义报错原话（去 ANSI、单行截断）。"""
    if not pane:
        return ""
    clean = _ANSI_RE.sub("", pane)
    matched: list[str] = []
    for raw_line in clean.splitlines():
        line = " ".join(raw_line.strip().split())
        if not line:
            continue
        if _KERNEL_ERROR_LINE_RE.search(line):
            if len(line) > max_chars:
                line = line[: max_chars - 1] + "…"
            if not matched or matched[-1] != line:
                matched.append(line)
    if not matched:
        return ""
    return " | ".join(matched[-max(1, max_lines) :])


def empty_answer_note(agent_type: str, pane: str) -> str:
    """拼装空答降级诊断说明，若有内核末屏报错原话则原样附带。"""
    base = (
        f"{agent_type} 未产出任何有效文本回复"
        "（可能启动异常、未认领会话或空答退回就绪屏）。"
    )
    excerpt = kernel_error_excerpt(pane)
    if excerpt:
        return f"{base} 内核末屏报错：{excerpt}"
    return base


def _ansi_codepage() -> int | None:
    """本机 ANSI 代码页（Windows 的 GetACP）。问不出来（非 Windows / 测试环境）→ None。

    模块级函数供测试 monkeypatch：判损坏阈值只依赖它的返回值，不依赖真在 Windows 上。
    """
    if not _WINDOWS:
        return None
    import ctypes

    with contextlib.suppress(Exception):
        return int(ctypes.windll.kernel32.GetACP())  # type: ignore[attr-defined]
    return None


class TmuxStartupError(RuntimeError):
    """会话启动失败：投喂启动命令后等不到 ready_signal 或在就绪前命中真实阻断。

    过去 open() 等不到就绪也无条件标 status='ready'，于是启动其实已崩溃（claude
    撞 session-id 冲突退出、认证墙、二进制缺失等）的死会话被当活会话复用，往 shell
    敲字、探针超时、空文本被跳过——永久静默。改为显式抛此异常，并携带来自本体
    ``SessionLaunchStage.failure_reason_codes`` 的结构化诊断字段，让上层直接消费
    单一真源原因码与渠道提示。
    """

    def __init__(
        self,
        tmux_name: str,
        tail: str,
        *,
        reason_code: str | None = None,
        kernel: str | None = None,
        blocker_name: str | None = None,
        remediation_hint: str | None = None,
    ) -> None:
        self.tmux_name = tmux_name
        self.tail = tail
        self.reason_code = reason_code
        self.kernel = kernel
        self.blocker_name = blocker_name
        self.remediation_hint = remediation_hint
        super().__init__(
            f"tmux session {tmux_name!r} never reached ready signal; pane tail:\n{tail}"
        )


class TmuxUnavailableError(TmuxStartupError):
    """本机未安装或找不到 tmux 可执行文件（清晰中文安装引导，禁抛裸 FileNotFoundError）。"""

    def __init__(self, message: str, *, tmux_name: str = "") -> None:
        self.tmux_name = tmux_name
        self.tail = message
        self.reason_code = "kernel_unavailable"
        self.kernel = None
        self.blocker_name = "tmux_missing"
        self.remediation_hint = message
        RuntimeError.__init__(self, message)


class TmuxTextEncodingError(RuntimeError):
    """win32 tmux 移植版无法无损携带这段文本（非 ASCII + 系统 ANSI 代码页非 UTF-8）。

    移植版客户端把宽字符命令行参数按系统 ANSI 代码页收窄后再发给服务端（2026-09-24
    实测 3.6a-win32：中文 ``中`` UTF-8 应为 e4b8ad，落进 pane 是 GBK 的 d6d0，被 pane
    按 UTF-8 解码成两个 U+FFFD；emoji 直接变 ``?``——WideCharToMultiByte best-fit 特征）。
    损坏**不可逆**且发生在 tmux 客户端进程内部，send-keys / set-buffer / display-message
    全部经 argv，无一幸免；文件载体 ``load-buffer`` 在移植版上挂死、``send-keys -H``
    静默无效（rc=0 什么都不发）。唯一出路是把系统 ANSI 代码页切成 UTF-8（65001），
    客户端收窄产物随即就是正确的 UTF-8 字节。
    """


TmuxSendErrorKind = Literal[
    "busy",
    "view_drifted",
    "submit_unconfirmed",
    "session_record_missing",
    "startup_auth_or_trust_blocked",
    "startup_process_exited",
    "other",
]

COLD_START_SEND_ERROR_KINDS: tuple[str, ...] = (
    "session_record_missing",
    "startup_auth_or_trust_blocked",
    "startup_process_exited",
)

# 服务端进程内冷启动版本降级缓存：仅在命中「即刻非零退出 + 全回滚区非法参数特征词 +
# 转录基线零变化」三条件静默回退后写入，按 (agent_type, binary_signature) 隔离。
_COLD_START_FALLBACK_LOCK = threading.Lock()
_COLD_START_FALLBACK_CACHE: set[tuple[str, str]] = set()


def _driver_binary_cache_key(driver: AgentDriver) -> str:
    """生成驱动对应的 CLI 二进制指纹键（路径 + mtime/size），版本升级后自动失效。"""
    located: str | None = None
    locate_fn = getattr(driver, "locate", None)
    if callable(locate_fn):
        with contextlib.suppress(Exception):
            located = locate_fn()
    if located:
        try:
            real = os.path.realpath(located)
            st = os.stat(real)
            return f"{real}:{int(st.st_mtime_ns)}:{int(st.st_size)}"
        except OSError:
            return str(located)
    return str(getattr(driver, "agent_type", "") or "unknown")


def is_cold_start_downgraded(driver: AgentDriver) -> bool:
    """判断该驱动当前版本是否已因不支持冷启动首句参数而写入进程内降级缓存。"""
    key = (driver.agent_type, _driver_binary_cache_key(driver))
    with _COLD_START_FALLBACK_LOCK:
        return key in _COLD_START_FALLBACK_CACHE


def mark_cold_start_downgraded(driver: AgentDriver) -> None:
    """将当前驱动版本写入进程内冷启动降级缓存，后续会话直接走三段式 fallback。"""
    key = (driver.agent_type, _driver_binary_cache_key(driver))
    with _COLD_START_FALLBACK_LOCK:
        _COLD_START_FALLBACK_CACHE.add(key)


def clear_cold_start_downgrade_cache() -> None:
    """清空进程内冷启动降级缓存（单测或版本重载使用）。"""
    with _COLD_START_FALLBACK_LOCK:
        _COLD_START_FALLBACK_CACHE.clear()


class _ColdStartFallbackRequested(RuntimeError):
    """模块内部信号：全回滚区三条件静默回退闸门命中，请求单次降级至三段式 fallback。"""

    def __init__(self, scrollback: str) -> None:
        self.scrollback = scrollback
        super().__init__("cold start silent fallback requested")


def _matches_any_pattern(text: str, patterns: tuple[str, ...]) -> bool:
    if not text or not patterns:
        return False
    plain = _ESCAPES.sub("", text)
    for pat in patterns:
        if not pat:
            continue
        try:
            if re.search(pat, plain, re.IGNORECASE | re.MULTILINE) is not None:
                return True
        except re.error:
            if pat.lower() in plain.lower():
                return True
    return False


class TmuxSendError(RuntimeError):
    """投喂消息给 agent TUI 确认未落地（重试耗尽仍未进入会话记录）或前置闸门拒绝。

    用于阻止驱动在确认提交失败或终端视图偏离时静默落入完成轮询并伪装已发送，让调用方、
    队列熔断器与页面立即收到结构化明确错误，而不是把未送达的消息静默耗尽超时或反复盲投。
    """

    def __init__(
        self,
        session_id: str,
        reason: str,
        *,
        tmux_name: str = "",
        attempts: int = 0,
        tail: str = "",
        error_kind: TmuxSendErrorKind = "other",
        reason_code: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.reason = reason
        self.tmux_name = tmux_name
        self.attempts = attempts
        self.tail = tail
        self.error_kind = error_kind
        self.reason_code = reason_code
        super().__init__(reason)


class _SessionVanished(RuntimeError):
    """抓屏失败且复核确认 tmux 会话已不存在。

    模块内部信号，NEVER 逸出到调用方——open() 把它转成 TmuxStartupError、send()
    把它转成 status='error' 的一轮结果。裸 CalledProcessError 穿透出去会绕开上层
    已有的启动失败处置（末屏 + 清半死会话 + 登记），调用方只拿到一页调用栈。
    """

    def __init__(self, last_pane: str, saw_pane: bool) -> None:
        self.last_pane = last_pane
        # 是否曾成功抓到过至少一次 pane：决定错误消息里给不给末屏。
        self.saw_pane = saw_pane
        super().__init__("tmux session vanished")


def _is_windows_stub_bash(path: str) -> bool:
    """判断路径是不是 Windows 自带的 WSL 转发器或应用执行别名（不能当 POSIX shell 用）。"""
    lower = path.replace("/", "\\").lower()
    return any(
        marker in lower
        for marker in ("\\system32\\", "\\syswow64\\", "\\windowsapps\\")
    )


def _windows_posix_shell() -> str | None:
    """定位 Windows 下可当 tmux 面板与 CoreAgent 默认 shell 的 Git Bash，找不到返回 None。

    win32 tmux 移植版给新面板挑默认 shell 的规则：server 进程的环境里有
    ``SHELL`` 就用它，没有就落到 cmd.exe。而 tmux server 的环境继承自「第一次
    把它拉起来的那个进程」——frago server 若从非 bash 环境（PowerShell / 开机
    自启 / 双击图标）启动，之后所有面板都是 cmd.exe，frago 拼的启动命令却是
    POSIX 语法（单引号 ``cd`` 前缀、``env K=V`` 前缀），cmd 一个都不认（2026-09-24
    实测）。故冷启动前显式 ``set-option -g default-shell`` 钉到 Git Bash，对已
    运行的 server 也生效，不再依赖它的启动环境。

    查找顺序：git.exe 同仓的 ``bin\\bash.exe``（常规安装 PATH 里有 git 没 bash）
    → 常见安装路径（含 C/D/E 盘、AppData、Scoop） → ``shutil.which``。
    ``C:\\Windows\\System32\\bash.exe`` 与 ``WindowsApps\\bash.exe`` 是 WSL 入口，
    无 WSL 发行版时直接退 1，命中也必须跳过。
    """
    git = shutil.which("git.exe")
    if git:
        git_dir = os.path.dirname(git)
        git_root = os.path.dirname(git_dir)
        for rel in (
            os.path.join(git_root, "bin", "bash.exe"),
            os.path.join(git_root, "usr", "bin", "bash.exe"),
            os.path.join(git_dir, "bash.exe"),
            os.path.join(git_root, "apps", "git", "current", "bin", "bash.exe"),
        ):
            if not _is_windows_stub_bash(rel) and os.path.isfile(rel):
                return rel

    common_candidates = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
        r"D:\Program Files\Git\bin\bash.exe",
        r"D:\Program Files (x86)\Git\bin\bash.exe",
        r"E:\Program Files\Git\bin\bash.exe",
        r"C:\Git\bin\bash.exe",
        r"D:\Git\bin\bash.exe",
        r"C:\msys64\usr\bin\bash.exe",
        r"D:\msys64\usr\bin\bash.exe",
    ]
    env = getattr(os, "environ", None)
    if isinstance(env, dict):
        exepath = env.get("EXEPATH", "").strip()
        if exepath:
            common_candidates.insert(0, os.path.join(exepath, "bin", "bash.exe"))
            common_candidates.insert(1, os.path.join(exepath, "usr", "bin", "bash.exe"))
        local_app_data = env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            common_candidates.append(
                os.path.join(local_app_data, "Programs", "Git", "bin", "bash.exe")
            )
        user_profile = env.get("USERPROFILE", "").strip()
        if user_profile:
            common_candidates.append(
                os.path.join(user_profile, "scoop", "apps", "git", "current", "bin", "bash.exe")
            )

    for cand in common_candidates:
        if not _is_windows_stub_bash(cand) and os.path.isfile(cand):
            return cand
    found = shutil.which("bash.exe")
    if found and not _is_windows_stub_bash(found):
        return found
    return None


def _windows_git_companion_dirs(bash_path: str | None) -> list[str]:
    """从定位到的 Git Bash 路径推导同仓配套工具目录（``bin``、``usr\\bin``、``mingw64\\bin``、``cmd``）。"""
    if not bash_path:
        return []
    bin_dir = os.path.dirname(bash_path)
    if not bin_dir:
        return []
    parent = os.path.dirname(bin_dir)
    basename_fn = getattr(os.path, "basename", lambda p: p.replace("/", "\\").rsplit("\\", 1)[-1])
    git_root = os.path.dirname(parent) if basename_fn(parent).lower() == "usr" else parent
    candidates = [
        bin_dir,
        os.path.join(git_root, "bin"),
        os.path.join(git_root, "usr", "bin"),
        os.path.join(git_root, "mingw64", "bin"),
        os.path.join(git_root, "cmd"),
    ]
    out: list[str] = []
    seen: set[str] = set()
    isdir = getattr(os.path, "isdir", lambda _: False)
    for d in candidates:
        key = d.lower()
        if d and key not in seen and isdir(d):
            seen.add(key)
            out.append(d)
    return out


def _default_runner(argv: list[str]) -> str:
    """跑一条 tmux 命令，返回 stdout（强制默认硬超时，防止挂死持锁线程）。

    显式按 UTF-8 解码：tmux 输出的 pane 文本就是 UTF-8（agent TUI 的框线符/中文），
    ``text=True`` 不给 encoding 时按系统 locale 解码，Windows 上默认 GBK——一旦 pane
    里出现 GBK 解不开的字节，reader 线程解码失败会把 stdout 记成 None，
    capture-pane 由此返回 None，后续一切 pane 正则判断全线 TypeError（原生
    Windows 实测，见 2026-09-24 webui 发消息排查）。
    """
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=tmux_command_timeout_s(),
    )
    return proc.stdout


def _ensure_tmux_binary(*, tmux_name: str = "") -> str:
    """前置探测本机是否存在 tmux 二进制；缺失时抛出清晰中文引导诊断异常（禁抛裸 FileNotFoundError）。"""
    exe = shutil.which("tmux")
    if not exe:
        raise TmuxUnavailableError(
            "未检测到 tmux 命令，无法启动会话终端。"
            "请先安装 tmux（macOS: brew install tmux；Ubuntu/Debian: sudo apt-get install -y tmux；"
            "Windows: winget install arndawg.tmux-windows）后再重试。",
            tmux_name=tmux_name,
        )
    return exe


def _probe_tmux_version(session: TmuxAgentSession) -> tuple[int, int] | None:
    """探测本次会话对应的 tmux 主次版本；测试 fake runner 除非显式覆盖否则返回 None。"""
    override = getattr(session, "_tmux_version_override", None)
    if override is not None:
        return override
    if not session._native_client:
        return None
    return detect_tmux_version()


def _wrap_exec_if_simple(cmd: str) -> str:
    """对单条启动命令前加 ``exec`` 替换 ``/bin/sh`` 外壳，保证 ``#{pane_current_command}``
    准确反映真实 agent 进程名且退出后不残留裸 shell 壳。含复合控制符时原样保留。"""
    stripped = cmd.strip()
    if not stripped or any(op in stripped for op in ("&&", "||", ";", "|", "\n")):
        return stripped
    if stripped.startswith("exec "):
        return stripped
    return f"exec {stripped}"


_SAFE_SHELL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")


def _quote_for_inner_posix(val: str) -> str:
    """在会被外层单引号包裹的 POSIX 命令片段中安全引用值。

    无单引号时优先使用双引号（转义 ``\\`` / ``\"`` / ``$`` / `` ` ``），避免在外层
    ``/bin/sh -c '...'`` 中出现 ``'\\''``，确保在 ``fish`` / ``nu`` / ``xonsh`` / ``pwsh``
    等非 POSIX 宿主 shell 下均零语法冲突。
    """
    if not val:
        return '""'
    if _SAFE_SHELL_TOKEN_RE.match(val):
        return val
    if "'" not in val:
        escaped = (
            val.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
        return f'"{escaped}"'
    return shlex.quote(val)


def _format_sh_c_invocation(shell_bin: str, inner: str) -> str:
    """构造跨 POSIX 与非 POSIX 宿主 shell（fish / nu / xonsh / pwsh）通用的 ``/bin/sh -c`` 调用。"""
    shell_tok = _quote_for_inner_posix(shell_bin)
    if "'" not in inner:
        return f"{shell_tok} -c '{inner}'"
    return f"{shell_tok} -c {shlex.quote(inner)}"


# pane 里跑着这些名字，说明**没有** agent 在跑：agent 早退了，只剩一个 shell 壳。
# 判据取「前台跑的是不是登录 shell」而不是「是不是叫 claude」：claude 把进程名设成
# 自己的版本号（实测 pane_current_command 报 ``2.1.250``），codex / opencode 各叫各的，
# 按名字白名单认 agent 等于每接一家改一次表，还会在版本一变时集体失灵。
_SHELL_COMMANDS = frozenset(
    {
        "zsh",
        "bash",
        "sh",
        "fish",
        "dash",
        "ksh",
        "tcsh",
        "csh",
        "login",
        "-zsh",
        "-bash",
        "nu",
        "xonsh",
        "pwsh",
    }
)


def tmux_name_for(session_id: str) -> str:
    """把 session_id 映射成它的 tmux 会话名。

    tmux 会话名禁止 ':' 和 '.'（它们是 tmux 的 session:window.pane 分隔符），故把非
    [A-Za-z0-9_-] 的字符统一替换为 '_'。抽成模块级函数是因为调用方（如 CLI 的 --json
    停机摘要）需要在不持有 session 对象时报出同一个名字——规则必须只有一处。
    """
    safe = "".join(c if (c.isalnum() or c in "_-") else "_" for c in session_id)
    return f"frago-agent-{safe}"


# ``capture-pane -e`` 里的转义（SGR、光标移动、OSC 标题等），去掉后与不带 ``-e`` 抓的纯文本一致。
_ESCAPES = re.compile(
    r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]"
)

@dataclass
class TurnResult:
    """一轮 send→done 的归一化结果。"""

    text: str
    raw_delta: str
    status: Literal["ok", "timeout", "needs_input", "error"]
    duration_ms: int
    started_at: datetime | None = None
    ended_at: datetime | None = None
    canonical_session_id: str | None = None
    tmux_name: str | None = None
    reason_code: str | None = None


def _pane_tail(pane: str, *, lines: int = 20) -> str:
    """从一屏 pane 里取"有内容的末尾若干行"，供启动失败上报。

    为什么不是直接 ``splitlines()[-lines:]``：claude 这类 TUI 把首启菜单（如
    workspace-trust 确认框、认证墙）渲染在屏幕上半区，下半区全是空行。取最后 20 行
    只会捞到一片空白——启动失败最需要看的那块屏反而被丢掉，用户/排查者只剩一句
    "never reached ready signal"、无从下手（这正是 workspace-trust 卡死当初报错空白
    的第二层原因）。故先滤掉纯空白行再取末尾 ``lines`` 行，让顶端锚定的菜单也露出来。
    """
    meaningful = [ln for ln in pane.splitlines() if ln.strip()]
    return "\n".join(meaningful[-lines:])


def _compute_delta(pre_snapshot: str, scrollback: str) -> str:
    """从完成后的全 scrollback 减去发送前快照，取本轮新增文本。

    pre_snapshot 的非空行出现在 scrollback 里；其后即本轮增量。难点是底部那行
    输入提示符在投喂后会变（"> " → "> hi"），用它做锚点会落空或定位到本轮末尾的
    新提示符。因此从 pre_snapshot 末行往上逐行试锚点，挑第一个"最后一次出现后仍
    有非空增量"的稳定行。全部落空时退化为返回整块 scrollback。
    """
    pre_lines = [ln for ln in pre_snapshot.splitlines() if ln.strip()]
    if not pre_lines:
        return scrollback
    sb_lines = scrollback.splitlines()
    for anchor in reversed(pre_lines):
        for idx in range(len(sb_lines) - 1, -1, -1):
            if sb_lines[idx] == anchor:
                remainder = sb_lines[idx + 1 :]
                if remainder:
                    return "\n".join(remainder)
                break
    return scrollback


class TmuxAgentSession:
    """一个常驻 tmux 会话的句柄 + 驱动原语。"""

    def __init__(
        self,
        session_id: str,
        driver: AgentDriver,
        cwd: str,
        *,
        native_session_id: bool = False,
        conv_key: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        width: int = 200,
        height: int = 50,
        runner: TmuxRunner | None = None,
        poll_interval_s: float = 0.3,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        tmux_target: str | None = None,
        tmux_name: str | None = None,
        origin: Literal["human", "worker"] | None = None,
    ) -> None:
        self.session_id = session_id
        self.driver = driver
        # 会话出身：WebUI 新建/续接时显式标为 "human"（或由 webui- 把手前缀认出），
        # 驱动认领编号时据此跳过派活记账，不再靠服务端进程的环境变量猜发起方。
        self.origin: Literal["human", "worker"] | None = (
            "human" if origin is None and session_id.startswith("webui-") else origin
        )
        # 借住模式：agent 跑在一个**别人的、已经存在的** tmux 会话里（典型是虚拟桌面的
        # 终端窗口 ``frago-stage``），而不是自己 new-session 一个。人看着桌面时看到的
        # 就是这个 worker 在干活。借住的会话不归本对象所有：open() 不建、close() 不杀，
        # 只把里面那个 agent 请出去，壳留给主人。
        self.tmux_target = tmux_target
        # session_id 是否已是 agent 原生真实会话 id（透传给 driver 决定是否跳过派生）。
        self.native_session_id = native_session_id
        # 干净的 conv_key（如 ``feishu:oc_xxx``）。区别于 session_id（PA 路径恰好等于
        # conv_key，但 WebUI native 路径是 claude uuid）：起会话时经 ``new-session -e``
        # 注入 FRAGO_CONV_KEY，让会话内的 ``frago agent attach`` 自解析自己归属哪个 conv。
        self.conv_key = conv_key
        # 额外注入会话环境的 KEY=VAL（如 --use-profile 解析出的 ANTHROPIC_BASE_URL /
        # ANTHROPIC_MODEL / ANTHROPIC_API_KEY）。经 new-session -e 注入，让会话内 claude
        # TUI 用指定 profile 的 endpoint/model/key 运行。值必须是字符串（tmux -e 要求）。
        self.env = env or {}
        # 这一场跑哪个模型。多数 agent 的模型走环境变量（claude 读 ANTHROPIC_MODEL），
        # 只认启动开关的那一类（``--model``）从这里进 driver。
        self.model = model
        self.cwd = strip_windows_drive_leading_slash(cwd)
        self.width = width
        self.height = height
        # conv_key 形如 ``feishu:oc_xxx`` 带冒号，原样当会话名会让 new-session 退非零、
        # 整条 channel 永远建不起会话。每个 session_id 仍稳定映射到唯一的名字
        # （claude --session-id 仍用原始 session_id 派生）。
        # tmux_name：调用方**已经知道**这个会话挂在哪个窗口里，直接照用，不再按 session_id
        # 派生。认领到真编号之后窗口会被改名（见 rename_tmux），名字自此与 session_id 分家；
        # 下一个进程要重新绑上它，只能靠先前记下的那个名字。与 borrow 语义的 tmux_target
        # 分开：这一个不改变"会话归谁所有"，close() 照旧收得走。
        #
        # 统一身份归位：若调用方未显式指定 tmux_name / tmux_target，且 driver 侧已绑定
        # 真实原生会话编号（如 agy / codex / opencode 渠道老会话续接），直接以该真实编号
        # 派生 tmux_name（``frago-agent-<真编号>``），与首次认领后的 rename_tmux 保持同一形状，
        # 避免窗口名与真实编号分家导致巡检失配或重启后重复拉窗。
        bound_native_id = (
            None if (tmux_name or tmux_target) else self.bound_native_session_id()
        )
        self.tmux_name = tmux_name or (
            tmux_target or tmux_name_for(bound_native_id or session_id)
        )
        self._run = runner or _default_runner
        # 是否真在驱动本机那个 tmux 客户端二进制。只有这种时候才需要迁就客户端自己的
        # 毛病（如 win32 移植版按 ANSI 代码页收窄 argv）；调用方塞了 fake runner 的
        # 场合（单测）根本没有客户端，那些迁就一律不做——否则同一套单测在 Windows 上
        # 会走另一条分支，结果随跑在谁的机器上而变。
        self._native_client = runner is None
        self._poll_interval_s = poll_interval_s
        self._sleep = sleep
        self._clock = clock
        # 同一场会话可能被几个线程同时投喂（页面上人连发两句、主控与人各发一句）。
        # 两个线程交错着往同一个输入框 send-keys，两句话会拼成一段谁也没说过的话。
        # 锁只包住「打字 + 回车」那一小段，NEVER 包住整轮等待——否则第二句话要等
        # 第一轮跑完（几十分钟）才排得进去，而 TUI 自己本来就会把新到的话排队。
        self._submit_lock = threading.Lock()
        self.status: Literal["starting", "ready", "busy", "idle", "timed_out", "dead"] = "starting"
        # 本进程当前是否正有活跃线程停留在 send() 调用栈内驱动本轮。
        # 与 status 严格正交：send() 超时返回后 _in_flight 必然归 False，此时 status 虽保守
        # 停留在 "busy"/"timed_out"，但后续空闲投喂与巡检可经权威适配器交叉核验并自愈回 "idle"。
        self._in_flight: bool = False
        # 最后一次成功抓到的可见 pane。抓屏偶发失败时顶上（本拍当作没有新内容），
        # 会话确认消失时作为末屏证据随异常/错误结果上报。None = 一次都没抓到过。
        self._last_pane: str | None = None
        # 这一场是被接管来的（tmux 里本来就活着），而不是本进程冷启动出来的。调用方
        # 据此如实报告"这一轮到底有没有付冷启动的代价"，NEVER 把接管说成冷启动。
        self.adopted = False
        # 本承载是否刚由本进程经 open() 冷启动就绪（非池复用、非 adopted），且尚未投递首条消息。
        # 跨进程冷启动的新承载物理上不可能继承前序已死亡进程的后台任务；
        # 首次投递或转录相对冷启动基线增长后即刻清零（PM-RELEASE-20261217-AGY-QUEUE-STUCK-1）。
        self._cold_start_pending_first_turn: bool = False
        self._cold_start_transcript_size: int | None = None
        # 该活会话在「本池实例」里自己的最后活动时间（wall clock）。open() 与每轮 send()
        # 结束时刷新。空闲回收据此算 idle 时长——NEVER 用 transcript 时间戳：--resume 一个
        # 旧 transcript 时它的最后记录可能是几小时前，会让刚预热的会话被秒判「闲了几小时」回收。
        self.last_active_at: datetime | None = None
        # 供单测覆盖 tmux 版本探测（正常路径为 None，走 detect_tmux_version）。
        self._tmux_version_override: tuple[int, int] | None = None
        # 轮询单拍状态缓存：_wait_for_any 当拍抓屏后挂载，供 completion_probe 与防抖复用，
        # 消除同拍重复 capture-pane / 重复 _claim_once / 重复 SQLite 查询。
        self._tick_pane: str | None = None
        self._tick_seq: int = 0
        self._tick_transcript_token: tuple[int, tuple[object, ...] | None] | None = None

    def current_poll_pane(self) -> str | None:
        """若当前处于 ``_wait_for_any`` 轮询拍内，返回本拍已抓的窗格文本；否则返回 None。"""
        return self._tick_pane

    def current_poll_seq(self) -> int:
        """当前轮询拍序号（非轮询期间保持上次值，仅 >0 且 _tick_pane 非 None 时处于活跃拍内）。"""
        return self._tick_seq if self._tick_pane is not None else 0

    def record_tick_transcript_token(self, token: tuple[object, ...] | None) -> None:
        """由完成探针在同拍记录轻量转录进度指纹，供 ``TranscriptSource.progress_token`` 零开销复用。"""
        if self._tick_pane is not None:
            self._tick_transcript_token = (self._tick_seq, token)

    def get_tick_transcript_token(self) -> tuple[bool, tuple[object, ...] | None]:
        """读取同拍已记录的转录进度指纹，返回 ``(是否命中本拍缓存, token)``。"""
        if (
            self._tick_pane is not None
            and self._tick_transcript_token is not None
            and self._tick_transcript_token[0] == self._tick_seq
        ):
            return True, self._tick_transcript_token[1]
        return False, None

    @contextlib.contextmanager
    def submit_guard(self, *, timeout_s: float = 30.0):
        """统一物理窗格跨进程 + 进程内重入写锁，覆盖 PA/WebUI 双池及外部 CLI 并发投喂。"""
        with pane_write_lock(tmux_name=self.tmux_name, timeout_s=timeout_s), self._submit_lock:
            yield

    # ── 身份归位辅助 ─────────────────────────────────────────────────
    def bound_native_session_id(self) -> str | None:
        """通过 driver 公共契约只读查询已绑定的真实原生会话编号；未绑定或不支持时返回 None。"""
        if self.native_session_id:
            return self.session_id
        source_factory = getattr(self.driver, "transcript_source", None)
        if not callable(source_factory):
            return None
        try:
            source = source_factory(self)
        except Exception:  # noqa: BLE001 — 探测失败静默回退，不阻断会话构造
            return None
        if source is None:
            return None
        try:
            native_id = getattr(source, "native_session_id", None)
        except Exception:  # noqa: BLE001
            return None
        return native_id if isinstance(native_id, str) and native_id.strip() else None

    # ── tmux 三件套 ────────────────────────────────────────────────
    def _tmux(self, *args: str) -> str:
        assert_tmux_allowed(
            args,
            native_client=self._native_client and self._run is _default_runner,
        )
        return self._run(build_tmux_argv(*args))

    def capture_pane(self, *, full: bool = False, colors: bool = False) -> str:
        """读屏。full=True 抓全 scrollback（-S -）；colors=True 带转义抓（-e）。"""
        argv = ["capture-pane", "-p", "-t", self.tmux_name]
        if full:
            argv += ["-S", "-"]
        if colors:
            argv += ["-e"]
        return self._tmux(*argv)

    def _capture_resilient(self, *, full: bool = False, colors: bool = False) -> str:
        """轮询专用读屏：把"抓不到"和"会话没了"分开。

        `tmux capture-pane` 对已消失的会话退非零，而会话消失的原因可能是 agent 自己
        崩了、也可能只是这一拍 tmux 忙。两者后果天差地别，故失败后必先复核会话是否
        还活着：活着就沿用上一拍的 pane 当本拍内容继续轮询（NEVER 因一次瞬时失败判死），
        确认已死才抛 _SessionVanished 交给上层收口。

        ``colors`` 只在 driver 声明要吃带颜色 pane 时打开（见 ``ready_signal_ansi``）。
        带颜色抓到的 pane 去掉转义才进 ``_last_pane``：那份缓存要喂给不带颜色的调用方（投喂 /
        完成轮询），夹着转义会污染它们的匹配。
        """
        try:
            if colors:
                pane = self.capture_pane(full=full, colors=True)
            else:
                pane = self.capture_pane(full=full)
        except Exception:
            if self.is_alive():
                return self._last_pane or ""
            raise _SessionVanished(self._last_pane or "", self._last_pane is not None) from None
        if not full:
            # 带颜色抓的那份去掉转义再进缓存：投喂 / 完成轮询吃的是纯文本，而就绪前会话
            # 自己退掉时报错附的末屏也从这里取——不存就只剩一句「未留下任何屏幕内容」。
            self._last_pane = _ESCAPES.sub("", pane) if colors else pane
        return pane

    def send_keys(self, *keys: str) -> None:
        """投喂按键/文本。键名（如 "Enter" / "Escape"）由调用方给。"""
        self._tmux("send-keys", "-t", self.tmux_name, *keys)

    # 块要小、块间要停一口气。两条各有各的缘由，别把其中一条当成另一条的余量。
    #
    # **小**：tmux send-keys 单条命令行有长度上限（实测约 15KB 触发 "command too long"）。
    # PA 的启动提示词（system prompt + bootstrap）可达 ~19KB，故按码点切块顺序发送。
    # 400 码点：中文按 3 字节算约 1.2KB/块，远低于上限；切点落在码点边界，不裂字。
    #
    # **停**：与 tmux 的上限无关，是迁就 claude TUI 的粘贴判定——它把「一口气到达的一长串
    # 按键」认成一次粘贴，超过约五行（本机 200 列下约一千字）就折叠成 ``[Pasted text #1]``，
    # 再展开时**正文顺序会被打乱**：2026-10-13 实测，1011 字的正文提交后，记录里成了
    # 「原文[878:] + 原文[:878]」，接缝落在一条图片路径中间，那条路径从此不再被当成图片，
    # 会话页照着正文那几行路径摆的缩略图就全成了「图片已不在」。块压到 400 码点、块间停
    # 一下，粘贴判定就不会起（同日实测：同样长度的正文逐字原样到达，接缝不再出现）。
    _SEND_TEXT_CHUNK = 400
    #: 块与块之间停多久（秒）。只用来断开粘贴判定的突发窗口，与上传/落盘无关。
    _SEND_TEXT_PAUSE_S = 0.2

    def send_text(self, text: str) -> None:
        """以字面文本发送（-l），不解释键名。

        - `--` 终止 tmux 选项解析：否则以 `-` 开头的文本（如 PA 提示词的
          `--- 待处理消息（N 条）---` 前缀）会被 send-keys 当成非法 flag 而退非零。
        - 超长文本按块切分多次发送，块与块之间留一口气：claude TUI 字面模式下不带
          Enter，分块投喂会原样拼接成同一行输入，提交（Enter）由 submit 单独负责；
          而块拆得够小、中间停得住，才不会被它当成一次粘贴折叠（见
          :data:`_SEND_TEXT_CHUNK`）。四家 TUI（claude / codex / opencode / agy）
          共用这一处，改这里四家一起改到。
        - 切块前先把 ``\t`` 展平为 4 个空格：claude TUI 收到整块含 ``\t`` 的输入时，
          会把 ``\t`` 在缓冲区里展开成 4 个空格，但光标只按原始码点数推进（每含 1 个
          ``\t`` 光标落后 3 位，块尾 ``3×N`` 个字留在光标右侧，被下一块插队顶到句末）；
          agy 则把 ``\t`` 当焦点切换键吞掉。切块前统一换成 4 个空格，分块长度与光标推进
          严格 1:1 对齐。
        - 原生 Windows 上非 ASCII 文本不直接进 argv：移植版客户端会把这类文本按系统
          ANSI 代码页**有损**收窄（见 :class:`TmuxTextEncodingError`），改由文件载体
          送到 agent 手里（见 :meth:`_nonascii_prompt_via_file`），argv 上只留 ASCII。
        """
        if not text:
            self._tmux("send-keys", "-t", self.tmux_name, "-l", "--", "")
            return
        if (
            self._native_client
            and _WINDOWS
            and not text.isascii()
            and _ansi_codepage() not in (None, 65001)
        ):
            text = self._nonascii_prompt_via_file(text)
        text = text.replace("\t", "    ")
        for i in range(0, len(text), self._SEND_TEXT_CHUNK):
            if i:
                self._sleep(self._SEND_TEXT_PAUSE_S)
            chunk = text[i : i + self._SEND_TEXT_CHUNK]
            self._tmux("send-keys", "-t", self.tmux_name, "-l", "--", chunk)

    # 非 ASCII 投喂改走文件载体时，文件落在系统临时目录下这个子目录里。
    _PROMPT_SPOOL_DIR = "frago-prompts"
    # 超过这个岁数的载体文件顺手清掉（秒）。投喂完 agent 立刻就读，留一天足够排查。
    _PROMPT_SPOOL_TTL_S = 24 * 3600

    def _nonascii_prompt_via_file(self, text: str) -> str:
        """把非 ASCII 文本落成 UTF-8 文件，返回一句纯 ASCII 的替代投喂内容。

        win32 tmux 移植版把命令行参数按系统 ANSI 代码页收窄，所以任何非 ASCII
        **字面量**都不能进 argv（见 :class:`TmuxTextEncodingError`）。但"去读这个
        文件"这句话本身是纯 ASCII 的：文本经文件到达 agent，argv 上没有一个字节需要
        收窄。2026-09-29 原生 Windows（代码页 936、系统 UTF-8 未开）实测：中文提示词
        落文件 + 投喂 ASCII 指令，agent 读到并按要求原样回答；回路方向的中文由
        capture-pane 的显式 UTF-8 解码正常带回，坏的从来只有投喂这一个方向。

        载体路径本身 MUST 是纯 ASCII——它也要经 argv。临时目录路径含非 ASCII（用户名
        是中文之类）或落盘失败时抛 :class:`TmuxTextEncodingError`，把"开系统级 UTF-8"
        那条指引留给用户，NEVER 把乱码喂给 agent。
        """
        spool = os.path.join(tempfile.gettempdir(), self._PROMPT_SPOOL_DIR)
        target = os.path.join(spool, f"prompt-{self.tmux_name}-{int(time.time() * 1000)}.txt")
        if not target.isascii():
            self._fail_text_encoding(f"载体路径本身含非 ASCII 字符：{target}")
        try:
            os.makedirs(spool, exist_ok=True)
            with open(target, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
        except OSError as exc:
            self._fail_text_encoding(f"载体文件写不下去：{exc}")
        self._prune_prompt_spool(spool)
        return (
            "This turn's instruction is stored as UTF-8 text in the file "
            f'"{target}". Read that file now and act on its contents exactly as if '
            "I had typed them here. Do not mention the file in your answer."
        )

    def _prune_prompt_spool(self, spool: str) -> None:
        """清掉过期的载体文件。清不动就算了，投喂本身不该因为清理失败而失败。"""
        cutoff = time.time() - self._PROMPT_SPOOL_TTL_S
        with contextlib.suppress(OSError):
            for name in os.listdir(spool):
                stale = os.path.join(spool, name)
                with contextlib.suppress(OSError):
                    if os.path.getmtime(stale) < cutoff:
                        os.remove(stale)

    def _fail_text_encoding(self, why: str) -> NoReturn:
        """非 ASCII 既进不了 argv、也落不成文件时的终点：报清楚并给出治本那条路。"""
        cp = _ansi_codepage()
        raise TmuxTextEncodingError(
            f"win32 tmux 移植版无法无损投喂非 ASCII 文本（本机系统 ANSI 代码页为 "
            f"{cp}）：文本会在 tmux 客户端内被按该代码页收窄、进 pane 即乱码，且"
            "send-keys/set-buffer 走 argv 全部如此、load-buffer 在移植版上挂死。"
            f"改走文件载体也没成功（{why}）。请开启 Windows 系统级 UTF-8 后重启系统"
            "再试：设置 → 时间和语言 → 语言和区域 → 管理语言设置 → 更改系统区域设置 → "
            "勾选「Beta 版: 使用 Unicode UTF-8 提供全球语言支持」。纯 ASCII 内容"
            "不受影响。"
        )

    # ── 生命周期 ───────────────────────────────────────────────────
    def _own_listed_id(self) -> str | None:
        """这场会话在清单上那一行的编号；起会话那一刻还认不出的那几家（codex / opencode）
        为 None——它们不声明身份，子会话也就无从挂靠（判据见
        :func:`frago.agent_driver.driver.listed_session_id`）。"""
        from frago.agent_driver.driver import listed_session_id

        return listed_session_id(
            self.driver.agent_type,
            self.session_id,
            native_session_id=self.native_session_id,
        )

    def canonical_session_id(self) -> str:
        """返回面向会话本体账本、调度历史与会话清单的唯一规范会话编号。"""
        from frago.agent_driver.driver import resolve_canonical_session_id

        claimed: str | None = None
        if self.driver.transcript_source is not None:
            with contextlib.suppress(Exception):
                src = self.driver.transcript_source(self)
                if src is not None and getattr(src, "native_session_id", None):
                    claimed = str(src.native_session_id)
        return resolve_canonical_session_id(
            self.driver.agent_type,
            self.session_id,
            native_session_id=self.native_session_id,
            claimed_session_id=claimed,
        )

    def _prepare_and_spawn(
        self,
        *,
        initial_prompt: str | None = None,
        require_existing_session: bool = False,
        remain_on_exit: bool = False,
    ) -> LaunchCtx:
        """构造统一启动上下文、对齐工作目录与环境并拉起 tmux 会话（冷启动直传与三段式共用）。"""
        if self._native_client:
            _ensure_tmux_binary(tmux_name=self.tmux_name)
        ctx = LaunchCtx(
            cwd=self.cwd,
            session_id=self.session_id,
            native_session_id=self.native_session_id,
            model=self.model,
            initial_prompt=initial_prompt,
            require_existing_session=require_existing_session,
        )
        # 驱动自声明启动工作目录归一化/同目录锁定（如 Codex rollout 原目录 realpath 锁定），
        # 零末端特判，在构造环境与 tmux -c 之前完成对齐。
        resolve_cwd_fn = getattr(self.driver, "resolve_launch_cwd", None)
        if callable(resolve_cwd_fn):
            with contextlib.suppress(Exception):
                resolved_cwd = resolve_cwd_fn(ctx)
                if isinstance(resolved_cwd, str) and resolved_cwd.strip():
                    self.cwd = strip_windows_drive_leading_slash(resolved_cwd.strip())
                    ctx = dataclasses.replace(ctx, cwd=self.cwd)

        merged_env: dict[str, str] = {}
        # Tier A：受管内核启动前会话级源头静音（优先于调用方显式 env 合并，调用方可覆写）
        readiness_spec = getattr(self.driver, "startup_readiness", None)
        if readiness_spec is not None and readiness_spec.prepare_env_and_flags is not None:
            with contextlib.suppress(Exception):
                tier_a_env = readiness_spec.prepare_env_and_flags(ctx)
                if isinstance(tier_a_env, dict):
                    merged_env.update(tier_a_env)
        if self.driver.session_env is not None:
            with contextlib.suppress(Exception):
                merged_env.update(self.driver.session_env(ctx))
        merged_env.update(self.env)
        _emp_id = (
            self.env.get("FRAGO_EMPLOYEE_ID")
            or merged_env.get("FRAGO_EMPLOYEE_ID")
            or (
                os.environ.get("FRAGO_EMPLOYEE_ID", "")
                if self.env.get("FRAGO_AGENT_ROLE") != "worker"
                else ""
            )
        ).strip()
        if _emp_id:
            merged_env["FRAGO_EMPLOYEE_ID"] = _emp_id
            if self.env.get("FRAGO_AGENT_ROLE") != "worker":
                merged_env["FRAGO_AGENT_ROLE"] = "employee"
                if not merged_env.get("FRAGO_EMPLOYEE_ROLE_TYPE"):
                    _rt = (
                        self.env.get("FRAGO_EMPLOYEE_ROLE_TYPE")
                        or (
                            os.environ.get("FRAGO_EMPLOYEE_ROLE_TYPE", "")
                            if os.environ.get("FRAGO_EMPLOYEE_ID", "").strip() == _emp_id
                            else ""
                        )
                    ).strip()
                    if not _rt:
                        with contextlib.suppress(Exception):
                            from frago.employee.service import resolve_employee_role_type

                            _rt = resolve_employee_role_type(_emp_id) or ""
                    if _rt:
                        merged_env["FRAGO_EMPLOYEE_ROLE_TYPE"] = _rt
            else:
                merged_env.pop("FRAGO_EMPLOYEE_ROLE_TYPE", None)
        elif self.env.get("FRAGO_AGENT_ROLE"):
            merged_env["FRAGO_AGENT_ROLE"] = self.env["FRAGO_AGENT_ROLE"]
            if self.env.get("FRAGO_AGENT_ROLE") == "worker":
                merged_env.pop("FRAGO_EMPLOYEE_ROLE_TYPE", None)
        for _proxy_name in _PROXY_ENV_NAMES:
            _proxy_val = os.environ.get(_proxy_name)
            if _proxy_val:
                merged_env.setdefault(_proxy_name, _proxy_val)
        for _iso_name in _ISOLATION_PATH_ENV_NAMES:
            _iso_val = os.environ.get(_iso_name)
            if _iso_val:
                merged_env.setdefault(_iso_name, _iso_val)
        _tmux_tmpdir = os.environ.get("TMUX_TMPDIR")
        if _tmux_tmpdir and "TMUX_TMPDIR" not in merged_env:
            merged_env["TMUX_TMPDIR"] = _tmux_tmpdir
        if self.conv_key:
            merged_env.setdefault("FRAGO_CONV_KEY", self.conv_key)
        from frago.session.self_id import _KERNEL_ENV_KEYS

        if self.driver.agent_type in _KERNEL_ENV_KEYS:
            merged_env.setdefault("FRAGO_CLI_AGENT", self.driver.agent_type)
        if self.driver.agent_type == "agy":
            merged_env.setdefault("AGY_CLI_MAC_OPTION_AS_ALT", "0")
        if self._own_listed_id():
            merged_env.setdefault("FRAGO_SESSION_ID", self._own_listed_id())
        elif self.session_id and (
            self.session_id.startswith("webui-")
            or self.driver.agent_type in ("agy", "codex", "opencode")
        ):
            merged_env.setdefault("FRAGO_LAUNCH_HANDLE", self.session_id)
        ctx = dataclasses.replace(ctx, env=dict(merged_env))

        # 闸门 3：通过 @ontological_action 守卫执行受管内核启动前置就绪准备（Tier B 幂等补缺）。
        # 仅在合法受管内核上触发（保留单测替身/虚拟驱动 100% 兼容）；磁盘异常绝不阻断启动。
        from frago.ontology import (
            KERNEL_STARTUP_POLICY_VERSION,
            active_agent_kernels,
            normalize_kernel_id,
        )

        _norm_kernel = normalize_kernel_id(self.driver.agent_type)
        if _norm_kernel in active_agent_kernels():
            from frago.ontology import (
                ActionContractError,
                OntologyError,
                ProjectionValidationError,
            )

            try:
                from frago.agent_driver.startup_readiness import (
                    prepare_kernel_startup_readiness,
                    resolve_delivery_surface,
                )

                prepare_kernel_startup_readiness(
                    agent_kernel_id=_norm_kernel,
                    cwd=self.cwd,
                    delivery_surface=resolve_delivery_surface(
                        merged_env,
                        origin=getattr(self, "origin", None),
                        conv_key=self.conv_key,
                    ),
                    allow_config_seed=True,
                    policy_version=KERNEL_STARTUP_POLICY_VERSION,
                    ctx=ctx,
                )
            except (ActionContractError, ProjectionValidationError, OntologyError):
                logger.error(
                    "startup_readiness ontology contract violation for kernel=%s",
                    _norm_kernel,
                    exc_info=True,
                )
                raise
            except Exception as exc:  # noqa: BLE001 — 预置尽力而为，严禁打断正常启动
                logger.warning(
                    "startup_readiness pre-seed degraded for kernel=%s: %s",
                    _norm_kernel,
                    exc,
                )

        if self._native_client and not self.tmux_target:
            _cwd_path = Path(self.cwd)
            _frago_root = (Path.home() / ".frago").resolve()
            _resolved = _cwd_path.resolve()
            if (
                _resolved == _frago_root or _frago_root in _resolved.parents
            ) and not _cwd_path.exists():
                with contextlib.suppress(OSError):
                    _cwd_path.mkdir(parents=True, exist_ok=True)

        if self.tmux_target:
            self._enter_target(ctx, merged_env)
        else:
            if self._native_client and "PATH" not in merged_env:
                cur_path = os.environ.get("PATH", "")
                extra_dirs: list[str] = []
                if callable(self.driver.locate):
                    with contextlib.suppress(Exception):
                        located = self.driver.locate()
                        if located:
                            loc_dir = os.path.dirname(located)
                            if loc_dir:
                                extra_dirs.append(loc_dir)
                if extra_dirs:
                    sep = os.pathsep
                    parts = [p for p in cur_path.split(sep) if p]
                    for d in reversed(extra_dirs):
                        if d not in parts:
                            parts.insert(0, d)
                    merged_env["PATH"] = sep.join(parts)
                elif cur_path:
                    merged_env["PATH"] = cur_path

            tmux_ver = _probe_tmux_version(self)
            use_dash_e = supports_new_session_env(tmux_ver)

            argv = [
                "new-session",
                "-d",
                "-s",
                self.tmux_name,
                "-x",
                str(self.width),
                "-y",
                str(self.height),
            ]
            if not _WINDOWS:
                argv += ["-c", self.cwd]
            if use_dash_e:
                for _k, _v in merged_env.items():
                    argv += ["-e", f"{_k}={_v}"]

            launch = self.driver.launch_command(ctx)
            if not use_dash_e and merged_env:
                env_prefix = " ".join(
                    f"{k}={shlex.quote(v)}" for k, v in merged_env.items()
                )
                launch_body = _wrap_exec_if_simple(f"env {env_prefix} {launch}")
            else:
                launch_body = _wrap_exec_if_simple(launch)
            if self.driver.agent_type in _KERNEL_ENV_KEYS:
                from frago.session.self_id import inherited_session_identity_unset_keys

                unset_keys = inherited_session_identity_unset_keys(keep=merged_env.keys())
                if unset_keys:
                    launch_body = f"unset {' '.join(unset_keys)} && {launch_body}"
            if _WINDOWS:
                launch_body = f"cd {shlex.quote(self.cwd)} && {launch_body}"

            posix_shell = (_windows_posix_shell() or "/bin/sh") if _WINDOWS else "/bin/sh"
            argv += [posix_shell, "-c", launch_body]
            if remain_on_exit and self._native_client:
                # 在真实 tmux 服务端同一次往返内原子开启 remain-on-exit，确保 40ms 级即刻退出也留存全回滚区与退出码
                argv += [";", "set-option", "-t", self.tmux_name, "remain-on-exit", "on"]
                self._tmux(*argv)
                spawned_owned = True
            else:
                self._tmux(*argv)
                spawned_owned = True
                with contextlib.suppress(Exception):
                    self._tmux(
                        "set-option",
                        "-t",
                        self.tmux_name,
                        "remain-on-exit",
                        "on" if remain_on_exit else "off",
                    )

            try:
                sid_tag = self.bound_native_session_id() or self._own_listed_id() or self.session_id
                if sid_tag:
                    with contextlib.suppress(Exception):
                        self._tmux("set-option", "-t", self.tmux_name, "@frago_sid", sid_tag)
            except BaseException:
                if spawned_owned:
                    with contextlib.suppress(Exception):
                        self.close()
                raise
        return ctx

    def open(
        self,
        *,
        ready_timeout_s: float = 30.0,
        require_existing_session: bool = False,
    ) -> None:
        """起 detached 会话、投喂启动命令、在就绪轮询内消解 Tier C 良性弹窗并秒级拦截 Tier D 阻断。

        借住模式（``tmux_target`` 给定）不建会话：先确认那个会话在、前台是一个空闲的
        shell，再把启动命令打进去。环境变量走命令行前缀（``env K=V …``），因为借住的
        会话早就起好了，``new-session -e`` 那条路不存在。
        """
        self._prepare_and_spawn(
            initial_prompt=None,
            require_existing_session=require_existing_session,
            remain_on_exit=False,
        )
        readiness_spec = getattr(self.driver, "startup_readiness", None)
        pre_handlers = (
            tuple(readiness_spec.pre_ready_modal_handlers)
            if readiness_spec is not None and readiness_spec.pre_ready_modal_handlers
            else ()
        )
        blocker_rules = (
            tuple(readiness_spec.startup_blocker_rules)
            if readiness_spec is not None and readiness_spec.startup_blocker_rules
            else ()
        )
        modal_attempts: dict[str, int] = {}
        active_blocker: str | None = None
        blocker_streak = 0
        blocker_first_seen_at: float | None = None

        deadline = (
            None
            if ready_timeout_s is None or ready_timeout_s <= 0
            else self._clock() + ready_timeout_s
        )
        reached = False
        opened_ok = False
        try:
            while True:
                pane = self._capture_resilient(colors=self.driver.ready_signal_ansi)
                self._tick_seq += 1
                self._tick_pane = pane
                if self.driver.ready_signal.matches(pane):
                    reached = True
                    break

                plain_pane = _ESCAPES.sub("", pane) if pane else ""
                now: float | None = None

                # Tier C：就绪前良性弹窗单键兜底（受单次启动最大触发次数上限约束）
                handled_modal = False
                if plain_pane and pre_handlers:
                    for handler in pre_handlers:
                        used = modal_attempts.get(handler.name, 0)
                        if used >= max(1, int(handler.max_attempts)):
                            continue
                        if handler.trigger.matches(plain_pane):
                            modal_attempts[handler.name] = used + 1
                            with contextlib.suppress(Exception):
                                handler.action(self)
                            active_blocker = None
                            blocker_streak = 0
                            blocker_first_seen_at = None
                            handled_modal = True
                            break

                # Tier D：启动期真实阻断秒级 fail-fast（同时满足 streak_required 与 min_duration_s）
                if not handled_modal and plain_pane and blocker_rules:
                    busy_now = False
                    if self.driver.is_busy is not None:
                        with contextlib.suppress(Exception):
                            busy_now = bool(self.driver.is_busy(plain_pane))
                    matched_rule = None
                    if not busy_now:
                        for rule in blocker_rules:
                            if rule.matches(plain_pane):
                                matched_rule = rule
                                break
                    if matched_rule is not None:
                        required_duration_s = max(0.0, float(matched_rule.min_duration_s))
                        if required_duration_s > 0.0 and now is None:
                            now = self._clock()
                        if active_blocker == matched_rule.name:
                            blocker_streak += 1
                            if required_duration_s > 0.0 and blocker_first_seen_at is None:
                                blocker_first_seen_at = now
                        else:
                            active_blocker = matched_rule.name
                            blocker_streak = 1
                            blocker_first_seen_at = now if required_duration_s > 0.0 else None
                        elapsed_blocked_s = (
                            (now - blocker_first_seen_at)
                            if (now is not None and blocker_first_seen_at is not None)
                            else 0.0
                        )
                        if matched_rule.is_triggered(
                            streak=blocker_streak,
                            elapsed_s=elapsed_blocked_s,
                        ):
                            self._fail_startup(
                                _pane_tail(plain_pane),
                                reason_code=matched_rule.reason_code,
                                blocker_name=matched_rule.name,
                                remediation_hint=matched_rule.remediation_hint,
                            )
                    else:
                        active_blocker = None
                        blocker_streak = 0
                        blocker_first_seen_at = None

                if deadline is not None:
                    if now is None:
                        now = self._clock()
                    if now >= deadline:
                        break
                self._sleep(self._poll_interval_s)
        except _SessionVanished as vanished:
            # agent 在就绪前自己退了（崩溃 / 启动失败 / 撞 id），tmux 会话随之消失。
            tail = _pane_tail(vanished.last_pane)
            self._fail_startup(
                tail or "(会话在就绪前已消失，未留下任何屏幕内容)",
                exit_code=1,
            )
        finally:
            self._tick_pane = None
            if not reached and not self.tmux_target and self.status != "dead":
                with contextlib.suppress(Exception):
                    self.close()

        if not reached:
            # 等不到就绪 = 启动失败。抓末屏经本体统一诊断并清理半死 tmux 壳，不留孤儿。
            tail = ""
            with contextlib.suppress(Exception):
                tail = _pane_tail(self.capture_pane())
            self._fail_startup(tail)

        # 保留既有就绪后一次性异常处理以保 100% 向后兼容；若中途异常/信号中断仍清理自有 tmux 壳。
        try:
            for handler in self.driver.exception_handlers:
                pane_now = ""
                with contextlib.suppress(Exception):
                    pane_now = self.capture_pane()
                if handler.trigger.matches(pane_now):
                    handler.action(self)
            self.status = "ready"
            self.adopted = False
            self.last_active_at = datetime.now(UTC)
            self._mark_fresh_cold_start()
            opened_ok = True
        finally:
            if not opened_ok and not self.tmux_target and self.status != "dead":
                with contextlib.suppress(Exception):
                    self.close()

    def can_use_cold_start_delivery(
        self,
        initial_prompt: str | None,
        *,
        require_existing_session: bool = False,
    ) -> bool:
        """按驱动本体契约判断是否启用冷启动首句直传（零 agent 名称硬编码）。"""
        if not initial_prompt or not initial_prompt.strip():
            return False
        if self.tmux_target is not None:
            return False
        spec = getattr(self.driver, "cold_start_spec", None)
        if spec is None:
            return False
        if self.driver.get_capability_level("cold_start_prompt_delivery") != "native":
            return False
        if is_cold_start_downgraded(self.driver):
            return False

        is_resuming = bool(
            require_existing_session
            or self.native_session_id
            or self.bound_native_session_id()
        )
        # 对 accepts_session_id=True（如调用方先 mint 新 UUID）且未强制要求既有记录的场景，
        # 按存在性探针区分「恢复旧会话」与「新建会话」：
        if (
            self.driver.accepts_session_id
            and not require_existing_session
            and self.native_session_id
            and spec.verify_resume_target_exists is not None
        ):
            probe_ctx = LaunchCtx(
                cwd=self.cwd,
                session_id=self.session_id,
                native_session_id=self.native_session_id,
                model=self.model,
                env=dict(self.env),
            )
            with contextlib.suppress(Exception):
                is_resuming = bool(spec.verify_resume_target_exists(probe_ctx))

        if is_resuming:
            return bool(spec.supports_resume_delivery)
        return bool(spec.supports_new_session_delivery)

    def _pane_dead_status(self) -> tuple[bool, int | None]:
        """探测当前冷启动窗格是否已退出，并返回 ``(is_dead, exit_code_or_none)``。"""
        try:
            self._tmux("has-session", "-t", self.tmux_name)
        except subprocess.CalledProcessError:
            return True, None
        try:
            raw = self._tmux(
                "list-panes", "-t", self.tmux_name, "-F", "#{pane_dead} #{pane_dead_status}"
            ).strip()
            if raw:
                lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                if lines:
                    parts = lines[0].split()
                    if parts and parts[0] == "1":
                        rc: int | None = None
                        if len(parts) >= 2:
                            with contextlib.suppress(ValueError):
                                rc = int(parts[1])
                        return True, rc
        except Exception:
            pass
        if self.has_live_agent() is False:
            return True, None
        return False, None

    def _capture_full_scrollback_safe(self) -> str:
        """使用 ``tmux capture-pane -p -S -`` 读取完整回滚区，避免顶部报错被帮助文本顶出可见屏。"""
        try:
            return self.capture_pane(full=True)
        except Exception:
            return self._last_pane or ""

    def _read_cold_start_baseline(self, spec: ColdStartSpec) -> Any:
        if spec.transcript_baseline is not None:
            try:
                return spec.transcript_baseline(self)
            except Exception:
                return None
        return self._current_transcript_size()

    def _is_cold_start_advanced(self, spec: ColdStartSpec, baseline: Any, current: Any) -> bool:
        if spec.has_transcript_advanced is not None:
            try:
                return bool(spec.has_transcript_advanced(self, baseline, current))
            except Exception:
                return False
        if isinstance(baseline, int) and isinstance(current, int):
            return current > baseline
        if baseline is None and isinstance(current, int):
            return current > 0
        return current is not None and baseline is not None and current != baseline

    def open_with_initial_prompt(
        self,
        prompt: str,
        *,
        require_existing_session: bool = False,
        on_launched: Callable[[], None] | None = None,
    ) -> tuple[str | None, str]:
        """冷启动首句直传主流程：前置存在性硬校验 → 通用短载体压缩 → 原子拉起 → 有界确认窗与三条件静默回退。

        返回 ``(baseline_marker, pre_snapshot)`` 供后续进入完成轮询；若确认窗内失败则清理
        半死窗格并抛出结构化 ``TmuxSendError``（或内部 ``_ColdStartFallbackRequested``）。
        """
        spec = self.driver.cold_start_spec
        if spec is None:
            raise RuntimeError(
                f"driver {self.driver.agent_type!r} has no cold_start_spec"
            )

        # 1. 启动前存在性硬校验（恢复既有会话缺失时严禁放行给 CLI 静默新建）
        must_exist = bool(
            require_existing_session
            or (self.native_session_id and not self.driver.accepts_session_id)
        )
        if must_exist and spec.verify_resume_target_exists is not None:
            check_ctx = LaunchCtx(
                cwd=self.cwd,
                session_id=self.session_id,
                native_session_id=self.native_session_id,
                model=self.model,
                env=dict(self.env),
                require_existing_session=True,
            )
            if not spec.verify_resume_target_exists(check_ctx):
                self.status = "dead"
                raise TmuxSendError(
                    self.session_id,
                    "原会话记录已不存在或无法读取，无法恢复该会话。",
                    tmux_name=self.tmux_name,
                    error_kind="session_record_missing",
                )

        # 2. 通用短载体落盘压缩（保留驱动可选定制钩子）
        prep_ctx = LaunchCtx(
            cwd=self.cwd,
            session_id=self.session_id,
            native_session_id=self.native_session_id,
            model=self.model,
            env=dict(self.env),
            initial_prompt=prompt,
            require_existing_session=must_exist,
        )
        if spec.prepare_prompt is not None:
            prepared_prompt = spec.prepare_prompt(prompt, prep_ctx)
        else:
            prepared_prompt = prepare_cold_start_prompt(
                prompt,
                agent_type=self.driver.agent_type,
                session_id=self.session_id,
            )

        # 3. 启动前锚定原生转录基线与完成探针基线
        baseline = self._read_cold_start_baseline(spec)
        baseline_marker: str | None = None
        if self.driver.completion_probe is not None:
            with contextlib.suppress(Exception):
                pre = self.driver.completion_probe(self)
                baseline_marker = pre.marker if pre else None

        # 4. 原子拉起带首句参数的 tmux 会话（确认窗内开启 remain-on-exit 以防即刻退出丢回滚区）
        start = self._clock()
        self._prepare_and_spawn(
            initial_prompt=prepared_prompt,
            require_existing_session=must_exist,
            remain_on_exit=True,
        )
        cold_opened = False
        try:
            # 合并启动若服务新建会话，进程带首句拉起后立即发射 claiming，防前端 90s launching 超时误杀
            if on_launched is not None:
                with contextlib.suppress(Exception):
                    on_launched()

            # 5. 有界确认窗轮询：转录推进 + 进程存活 / 全回滚区三条件静默回退 / Tier C 良性弹窗 / Tier D 阻断分流
            confirm_deadline = start + max(0.0, float(spec.confirm_window_s))
            hook_state: dict[str, Any] = {
                "prepared_prompt": prepared_prompt,
                "raw_prompt": prompt,
            }
            readiness_spec = getattr(self.driver, "startup_readiness", None)
            pre_handlers = (
                tuple(readiness_spec.pre_ready_modal_handlers)
                if readiness_spec is not None
                else ()
            )
            blocker_rules = (
                tuple(readiness_spec.startup_blocker_rules)
                if readiness_spec is not None
                else ()
            )
            modal_attempts: dict[str, int] = {}
            active_blocker: str | None = None
            block_streak = 0
            blocker_first_seen_at: float | None = None
            last_visible_pane = ""

            while True:
                now = self._clock()
                dead, exit_code = self._pane_dead_status()
                if dead:
                    full_scrollback = self._capture_full_scrollback_safe()
                    with contextlib.suppress(Exception):
                        self.close()
                    self.status = "dead"
                    cur_baseline = self._read_cold_start_baseline(spec)
                    advanced = self._is_cold_start_advanced(spec, baseline, cur_baseline)

                    # TC-4a：会话记录缺失绝对禁止静默回退，直接映射 409 session_record_missing
                    if _matches_any_pattern(full_scrollback, spec.missing_session_patterns):
                        raise TmuxSendError(
                            self.session_id,
                            "原会话记录已不存在或无法读取，请新建任务继续。",
                            tmux_name=self.tmux_name,
                            tail=_pane_tail(full_scrollback),
                            error_kind="session_record_missing",
                            reason_code="startup_session_missing",
                        )

                    # 全回滚区三条件静默回退闸门（仅当三条件全部成立才允许单次静默降级 fallback）
                    cond1_fast_nonzero = (now - start) <= spec.fallback_exit_window_s and (
                        exit_code is None or exit_code != 0
                    )
                    cond2_unsupported_flag = _matches_any_pattern(
                        full_scrollback, spec.unsupported_flag_patterns
                    )
                    cond3_zero_transcript_change = (not advanced) and (
                        baseline is not None or spec.transcript_baseline is None
                    )
                    if cond1_fast_nonzero and cond2_unsupported_flag and cond3_zero_transcript_change:
                        mark_cold_start_downgraded(self.driver)
                        raise _ColdStartFallbackRequested(full_scrollback)

                    plain_scrollback = _ESCAPES.sub("", full_scrollback) if full_scrollback else ""
                    matched_dead_blocker = None
                    if plain_scrollback and blocker_rules:
                        for rule in blocker_rules:
                            if rule.matches(plain_scrollback):
                                matched_dead_blocker = rule
                                break
                    if matched_dead_blocker is not None:
                        raise TmuxSendError(
                            self.session_id,
                            "代理需要先完成登录授权或确认目录信任，请完成授权后再试。",
                            tmux_name=self.tmux_name,
                            tail=_pane_tail(full_scrollback),
                            error_kind="startup_auth_or_trust_blocked",
                            reason_code=matched_dead_blocker.reason_code,
                        )

                    if _matches_any_pattern(full_scrollback, spec.startup_block_patterns):
                        raise TmuxSendError(
                            self.session_id,
                            "代理需要先完成登录授权或确认目录信任，请完成授权后再试。",
                            tmux_name=self.tmux_name,
                            tail=_pane_tail(full_scrollback),
                            error_kind="startup_auth_or_trust_blocked",
                            reason_code=None,
                        )

                    raise TmuxSendError(
                        self.session_id,
                        "代理进程启动后立即退出，请重试或查看服务日志后再试。",
                        tmux_name=self.tmux_name,
                        tail=_pane_tail(full_scrollback),
                        error_kind="startup_process_exited",
                        reason_code="startup_process_exited",
                    )

                pane = ""
                try:
                    pane = self.capture_pane()
                    self._last_pane = pane
                    last_visible_pane = pane
                except Exception:
                    pane = last_visible_pane

                # 优先核验原生转录基线推进（首句已确定落地）
                cur_baseline = self._read_cold_start_baseline(spec)
                if self._is_cold_start_advanced(spec, baseline, cur_baseline):
                    with contextlib.suppress(Exception):
                        self._tmux("set-option", "-t", self.tmux_name, "remain-on-exit", "off")
                    self.status = "ready"
                    self.adopted = False
                    self.last_active_at = datetime.now(UTC)
                    self.consume_cold_start_exemption()
                    cold_opened = True
                    return baseline_marker, pane

                plain_pane = _ESCAPES.sub("", pane) if pane else ""

                # Tier C：确认窗内就绪前良性弹窗单键兜底（受单次启动最大触发次数约束）
                handled_modal = False
                if plain_pane and pre_handlers:
                    for handler in pre_handlers:
                        used = modal_attempts.get(handler.name, 0)
                        if used >= max(1, int(handler.max_attempts)):
                            continue
                        if handler.trigger.matches(plain_pane):
                            modal_attempts[handler.name] = used + 1
                            with contextlib.suppress(Exception):
                                handler.action(self)
                            active_blocker = None
                            block_streak = 0
                            blocker_first_seen_at = None
                            handled_modal = True
                            break

                # 启动窗内若明确命中缺失会话提示（如 CLI 不退出仅告警的场景）
                if not handled_modal and pane and _matches_any_pattern(pane, spec.missing_session_patterns):
                    with contextlib.suppress(Exception):
                        self.close()
                    self.status = "dead"
                    raise TmuxSendError(
                        self.session_id,
                        "原会话记录已不存在或无法读取，请新建任务继续。",
                        tmux_name=self.tmux_name,
                        tail=_pane_tail(pane),
                        error_kind="session_record_missing",
                        reason_code="startup_session_missing",
                    )

                # 启动窗内命中鉴权登录墙 / 目录信任 / 首次引导 / 单写者锁 / 危险模式 / API Key / Codex 四选一目录模态
                busy_now = False
                if not handled_modal and pane and self.driver.is_busy is not None:
                    with contextlib.suppress(Exception):
                        busy_now = bool(self.driver.is_busy(pane))
                matched_blocker = None
                if not handled_modal and plain_pane and not busy_now and blocker_rules:
                    for rule in blocker_rules:
                        if rule.matches(plain_pane):
                            matched_blocker = rule
                            break
                if (
                    not handled_modal
                    and pane
                    and not busy_now
                    and (
                        matched_blocker is not None
                        or _matches_any_pattern(pane, spec.startup_block_patterns)
                    )
                ):
                    blocker_key = (
                        matched_blocker.name if matched_blocker is not None else "__legacy_block__"
                    )
                    if active_blocker == blocker_key:
                        block_streak += 1
                        if blocker_first_seen_at is None:
                            blocker_first_seen_at = now
                    else:
                        active_blocker = blocker_key
                        block_streak = 1
                        blocker_first_seen_at = now
                    elapsed_blocked_s = (
                        (now - blocker_first_seen_at)
                        if blocker_first_seen_at is not None
                        else 0.0
                    )
                    blocker_triggered = (
                        matched_blocker.is_triggered(
                            streak=block_streak,
                            elapsed_s=elapsed_blocked_s,
                        )
                        if matched_blocker is not None
                        else (block_streak >= 2)
                    )
                    if blocker_triggered:
                        with contextlib.suppress(Exception):
                            self.close()
                        self.status = "dead"
                        raise TmuxSendError(
                            self.session_id,
                            "代理需要先完成登录授权或确认目录信任，请完成授权后再试。",
                            tmux_name=self.tmux_name,
                            tail=_pane_tail(pane),
                            error_kind="startup_auth_or_trust_blocked",
                            reason_code=(
                                matched_blocker.reason_code
                                if matched_blocker is not None
                                else None
                            ),
                        )
                elif not handled_modal:
                    active_blocker = None
                    block_streak = 0
                    blocker_first_seen_at = None

                # 驱动级确认窗内钩子（如 OpenCode 四条件唯一单键 Enter 状态机）
                if not handled_modal and spec.post_launch_poll_hook is not None and pane:
                    with contextlib.suppress(Exception):
                        spec.post_launch_poll_hook(self, pane, baseline, now, hook_state)

                if now >= confirm_deadline:
                    # 截止瞬间最后复核一次转录，避免恰好卡边误报
                    final_baseline = self._read_cold_start_baseline(spec)
                    if self._is_cold_start_advanced(spec, baseline, final_baseline):
                        with contextlib.suppress(Exception):
                            self._tmux("set-option", "-t", self.tmux_name, "remain-on-exit", "off")
                        self.status = "ready"
                        self.adopted = False
                        self.last_active_at = datetime.now(UTC)
                        self.consume_cold_start_exemption()
                        cold_opened = True
                        return baseline_marker, pane
                    with contextlib.suppress(Exception):
                        self.close()
                    self.status = "dead"
                    raise TmuxSendError(
                        self.session_id,
                        "冷启动首句投喂未落地：确认窗内未检测到会话记录推进，已停止且未重发。",
                        tmux_name=self.tmux_name,
                        tail=_pane_tail(pane),
                        error_kind="submit_unconfirmed",
                    )

                self._sleep(self._poll_interval_s)
        finally:
            if not cold_opened and not self.tmux_target and self.status != "dead":
                with contextlib.suppress(Exception):
                    self.close()

    def await_cold_start_turn(
        self,
        prompt: str,
        *,
        baseline_marker: str | None,
        pre_snapshot: str,
        timeout_s: float | None = None,
    ) -> TurnResult:
        """在冷启动首句已确认落地后，接续进入统一完成轮询并产出归一化 TurnResult。"""
        start = self._clock()
        started_wall = datetime.now()
        self._in_flight = True
        self.status = "busy"
        try:
            return self._poll_turn_completion(
                prompt,
                start=start,
                started_wall=started_wall,
                timeout_s=timeout_s,
                pre_snapshot=pre_snapshot,
                baseline_marker=baseline_marker,
            )
        except _SessionVanished as vanished:
            self.status = "dead"
            self.last_active_at = datetime.now(UTC)
            duration_ms = max(0, int((self._clock() - start) * 1000))
            ended_wall = datetime.now()
            if duration_ms > 0 and ended_wall <= started_wall:
                ended_wall = started_wall + timedelta(milliseconds=duration_ms)
            tail = "\n".join(vanished.last_pane.splitlines()[-20:])
            note = (
                f"tmux session {self.tmux_name!r} disappeared mid-turn; "
                "the agent process is gone and this turn produced no answer."
            )
            if tail:
                note = f"{note}\n--- last pane ---\n{tail}"
            return TurnResult(
                text=note,
                raw_delta=vanished.last_pane,
                status="error",
                duration_ms=duration_ms,
                started_at=started_wall,
                ended_at=ended_wall,
                canonical_session_id=self.canonical_session_id(),
                tmux_name=self.tmux_name,
            )
        except Exception:
            if self.status == "busy":
                self.status = "idle"
                self.last_active_at = datetime.now(UTC)
            raise
        finally:
            self._in_flight = False

    def _current_transcript_size(self) -> int | None:
        """查询当前会话转录文件大小（字节），用于检测冷启动后是否已发生外部/并发写入。"""
        family = getattr(self.driver, "agent_type", None)
        if not family:
            return None
        try:
            from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

            adapter = get_kernel_session_adapter(family)
            sid = self.bound_native_session_id() or self.session_id
            transcript = adapter.locate_transcript(sid)
            if transcript is None or not transcript.is_file():
                return 0
            return int(transcript.stat().st_size)
        except Exception:  # noqa: BLE001
            return None

    def _mark_fresh_cold_start(self) -> None:
        """标记本次刚完成冷启动 open()、尚未投递首条消息，并记录转录基线大小。"""
        self._cold_start_pending_first_turn = True
        self._cold_start_transcript_size = self._current_transcript_size()

    def consume_cold_start_exemption(self) -> None:
        """一次性消费并清零冷启动首拍豁免标记，确保绝不泄露给后续回合。"""
        self._cold_start_pending_first_turn = False
        self._cold_start_transcript_size = None

    def is_cold_start_pending_first_turn(self) -> bool:
        """判断是否仍处于刚冷启动且尚未写入新轮次的首拍窗口。"""
        if not self._cold_start_pending_first_turn or self.adopted:
            return False
        baseline = self._cold_start_transcript_size
        if baseline is not None:
            cur_size = self._current_transcript_size()
            if cur_size is not None and cur_size > baseline:
                self.consume_cold_start_exemption()
                return False
        return True

    def _enter_target(self, ctx: LaunchCtx, env: dict[str, str]) -> None:
        """借住模式的起步：确认会话在、前台空闲，再把启动命令打进那个 shell。"""
        if not self.is_alive():
            raise TmuxStartupError(
                self.tmux_name, f"要借住的 tmux 会话 {self.tmux_name!r} 不存在"
            )
        live = self.has_live_agent()
        if live is True:
            raise TmuxStartupError(
                self.tmux_name,
                f"tmux 会话 {self.tmux_name!r} 的前台正跑着 {self.pane_command()!r}，"
                "不是空闲的 shell，不能往里再起一个 agent",
            )
        parts = [f"cd {_quote_for_inner_posix(self.cwd)}", "clear"]
        if env:
            prefix = " ".join(f"{k}={_quote_for_inner_posix(v)}" for k, v in env.items())
            parts.append(f"env {prefix} {self.driver.launch_command(ctx)}")
        else:
            parts.append(self.driver.launch_command(ctx))
        inner = " && ".join(parts)
        shell_bin = (_windows_posix_shell() or "/bin/sh") if _WINDOWS else "/bin/sh"
        self.send_text(_format_sh_c_invocation(shell_bin, inner))
        self.send_keys("Enter")

    def _fail_startup(
        self,
        tail: str,
        *,
        reason_code: str | None = None,
        blocker_name: str | None = None,
        remediation_hint: str | None = None,
        exit_code: int | None = None,
    ) -> NoReturn:
        """启动失败的统一收口：清半死的 tmux 壳、标死、经本体诊断契约补齐结构化原因码后抛 TmuxStartupError。"""
        with contextlib.suppress(Exception):
            self.close()
        self.status = "dead"
        resolved_reason = reason_code
        resolved_blocker = blocker_name
        resolved_hint = remediation_hint
        kernel_id = str(getattr(self.driver, "agent_type", "") or "").strip().lower() or None
        try:
            from frago.ontology import (
                SESSION_VALID_KERNELS,
                classify_launch_failure_reason,
                normalize_kernel_id,
            )

            norm_k = normalize_kernel_id(kernel_id)
            if norm_k in SESSION_VALID_KERNELS:
                from frago.agent_driver.startup_readiness import (
                    diagnose_harness_startup_block,
                    resolve_delivery_surface,
                )

                diag = diagnose_harness_startup_block(
                    agent_kernel_id=norm_k,
                    delivery_surface=resolve_delivery_surface(
                        self.env,
                        origin=getattr(self, "origin", None),
                        conv_key=self.conv_key,
                    ),
                    pane_tail=tail,
                    exit_code=exit_code,
                    explicit_reason_code=resolved_reason,
                    blocker_name=resolved_blocker,
                    remediation_hint=resolved_hint,
                )
                resolved_reason = diag.get("reason_code") or resolved_reason
                resolved_blocker = diag.get("blocker_name") or resolved_blocker
                resolved_hint = diag.get("remediation_hint") or resolved_hint
            elif resolved_reason is None:
                resolved_reason = classify_launch_failure_reason(
                    pane_tail=tail,
                    exit_code=exit_code,
                )
        except Exception:  # noqa: BLE001 — 诊断失败不掩盖原始启动失败
            pass
        raise TmuxStartupError(
            self.tmux_name,
            tail,
            reason_code=resolved_reason,
            kernel=kernel_id,
            blocker_name=resolved_blocker,
            remediation_hint=resolved_hint,
        )

    # 借住模式下请 agent 退场时，每一步之后最多等这么多拍再看前台回没回到 shell。
    _QUIT_POLLS = 20
    # 退场步骤。TUI 类 agent 都把「退出」做成两连击（claude：Ctrl-C 两下、Ctrl-D 两下，
    # 第二下要在约一秒内到，否则只是又一次打断）——所以一步里的几个键连着发，
    # 中间只隔一拍。2026-09-07 实测：两下 C-c 隔了六秒，claude 停在
    # 「Interrupted · What should Claude do instead?」没退。
    _QUIT_STEPS: tuple[tuple[str, ...], ...] = (
        ("C-c", "C-c"),
        ("text:/exit", "Enter"),
        ("C-d", "C-d"),
    )

    def close(self) -> None:
        if self.tmux_target:
            self._quit_agent_in_target()
            self.status = "dead"
            return
        self._tmux("kill-session", "-t", self.tmux_name)
        self.status = "dead"

    def rename_tmux(self, session_id: str) -> bool:
        """把这个窗口改成 ``session_id`` 派生的名字。改不动返回 False，NEVER 抛。

        **为什么非改不可。** 页面新建一场 codex / opencode 会话时，真编号要等会话起来
        之后才认领得到，在那之前这个窗口只能先挂在 frago 自己 mint 的把手底下
        （``frago-agent-webui-<uuid>``）。名字一旦和真编号分家，常驻池重启后就按真编号
        找不到这个窗口——于是另起一个窗口去 ``codex resume`` 同一场对话，撞上单写者
        锁；而原来那个窗口还攥着锁留在原地，谁也收不走（20261009 现场）。本进程内那张
        别名表只在内存里，重启就没，所以名字本身必须是稳定的那一个。

        **对象自己的 ``session_id`` 一个字都不改。** driver 侧的认领映射（codex /
        opencode 的 binding）正是拿它当键，改了等于让 driver 重认一遍，两场会话的记录
        就此互串。

        借住别人的会话（``tmux_target``）一律不动：那个窗口是主人的，改名等于替他改。
        """
        if self.tmux_target:
            return False
        target = tmux_name_for(session_id)
        if target == self.tmux_name:
            return True
        try:
            self._tmux("rename-session", "-t", self.tmux_name, target)
        except Exception:  # noqa: BLE001 — 改不动只是名字留在原处，NEVER 因此中断这一轮
            return False
        self.tmux_name = target
        with contextlib.suppress(Exception):
            self._tmux("set-option", "-t", self.tmux_name, "@frago_sid", session_id)
        return True

    def _quit_agent_in_target(self) -> None:
        """把借住会话里的 agent 请出去，壳留给主人。

        NEVER kill-session：那个会话是别人的（虚拟桌面的终端就靠它活着），杀了等于
        把桌面的终端窗口连根拔掉。也 NEVER 往一个已经回到 shell 的窗口里再发退出键
        ——``C-d`` 落在空 shell 上会让 shell 退出，tmux 会话随之消失，后果一样。
        所以每发一步之前都先问「前台还是不是 agent」，问不出来（None）就停手：宁可
        留一个还开着的 TUI 给人去关，也不能拿主人的会话冒险。
        """
        for step in self._QUIT_STEPS:
            if self.has_live_agent() is not True:
                return
            for i, key in enumerate(step):
                if i:
                    self._sleep(self._poll_interval_s)
                with contextlib.suppress(Exception):
                    if key.startswith("text:"):
                        self.send_text(key[len("text:"):])
                    else:
                        self.send_keys(key)
            for _ in range(self._QUIT_POLLS):
                self._sleep(self._poll_interval_s)
                if self.has_live_agent() is not True:
                    return

    def is_alive(self) -> bool:
        try:
            self._tmux("has-session", "-t", self.tmux_name)
        except subprocess.CalledProcessError:
            return False
        try:
            raw = self._tmux(
                "list-panes", "-t", self.tmux_name, "-F", "#{pane_dead}"
            ).strip()
            if raw:
                flags = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                if flags and all(f == "1" for f in flags):
                    return False
        except Exception:
            pass
        return True

    def pane_command(self) -> str:
        """pane 里此刻跑在前台的是什么。问不出来返回空串，NEVER 抛。"""
        try:
            return self._tmux(
                "display-message", "-p", "-t", self.tmux_name, "#{pane_current_command}"
            ).strip()
        except Exception:
            return ""

    def created_at(self) -> float | None:
        """这个 tmux 会话是什么时候建起来的（epoch 秒）。问不出来返回 None，NEVER 抛。

        **认领会话编号要用它当锚点。** ``frago agent start`` 与之后的每一次
        ``frago agent send`` 是各自独立的进程，driver 进程内记下的"启动时刻"活不过
        第一条命令；而有的 agent（agy）要等第一轮提交之后才会有会话编号，认领因此正好
        发生在启动进程早已退出的那一刻。tmux 自己记着这个时刻，跨进程都问得到。

        精度是秒。当锚点够用——要的只是"不比这一场更早"，而会话编号总是在这之后才
        出现的。
        """
        try:
            raw = self._tmux(
                "display-message", "-p", "-t", self.tmux_name, "#{session_created}"
            ).strip()
        except Exception:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    def has_live_agent(self) -> bool | None:
        """这个 tmux 会话里还有没有一个活着的 agent 进程。**三态，不是布尔。**

        - ``True``  —— 前台跑着非 shell 的东西，也就是 agent 还在
        - ``False`` —— 前台就是登录 shell，agent 早退了，只剩一个空壳
        - ``None``  —— 问不出来（tmux 这一拍不答、版本不支持这个格式）

        必须三态，因为**两个调用点的安全方向正好相反**：复用一场自己起的会话时，一次
        瞬时问不出来绝不能当成"它死了"——那会把一场健康的常驻会话杀了重建，正是要消灭
        的浪费；而接管一场来路不明的孤儿时，问不出来就绝不能当成"它活着"——那会把话打
        进一个其实没人接的窗口，这一轮永久静默。合并成布尔，必然在其中一边犯错。

        **这是"能不能说话"的判据，不是"闲不闲"的判据。** 会话在忙同样返回 ``True``——
        忙着正说明它活得好好的，该做的是把话排给它，而不是把它杀了重来。
        """
        command = self.pane_command()
        if not command:
            return None
        # 长得像路径 → 认不出前台到底是什么（win32 移植版的截断进程名，见
        # ``_PATH_LIKE_COMMAND`` 处的说明）。按"问不出来"降级而不是硬猜：复用侧
        # （pool 自家会话）当还活着、不误杀；接管侧（来路不明的孤儿）当不接管、
        # 宁可重建——两个调用点的安全方向各自落位，NEVER 拿猜的值过 shell 名单。
        if _PATH_LIKE_COMMAND.search(command):
            return None
        return command not in _SHELL_COMMANDS

    # ── 通用原语：发送前快照 → 提交 → 轮询完成 → 取 delta ──────────────
    def send(
        self,
        prompt: str,
        *,
        timeout_s: float | None = None,
        on_submitted: Callable[[], None] | None = None,
    ) -> TurnResult:
        """投喂一轮并等到它停下来。

        ``timeout_s=None``（缺省）或 ``<=0`` = **本轮不设时间上限**：一直等到答完 /
        撞上 needs_input 门 / 会话消失。一轮任务该跑多久由任务决定，不由一个拍脑袋
        的秒数决定——墙钟到点就把还在干活的 worker 判死，产出丢失且无人知道它其实
        还在跑。要上限的调用方自己传一个正数。
        """
        start = self._clock()
        started_wall = datetime.now()
        self._in_flight = True
        self.status = "busy"
        try:
            return self._send_turn(
                prompt,
                start=start,
                started_wall=started_wall,
                timeout_s=timeout_s,
                on_submitted=on_submitted,
            )
        except _SessionVanished as vanished:
            # 会话在本轮途中消失（agent 崩溃 / 被外部 kill）。这一轮没有答案，但它是
            # 一个可报告的结果而不是异常：调用方据 status='error' 走既有的失败分支，
            # NEVER 把裸 CalledProcessError 抛给它。
            self.status = "dead"
            self.last_active_at = datetime.now(UTC)
            duration_ms = max(0, int((self._clock() - start) * 1000))
            ended_wall = datetime.now()
            if duration_ms > 0 and ended_wall <= started_wall:
                ended_wall = started_wall + timedelta(milliseconds=duration_ms)
            tail = "\n".join(vanished.last_pane.splitlines()[-20:])
            note = (
                f"tmux session {self.tmux_name!r} disappeared mid-turn; "
                "the agent process is gone and this turn produced no answer."
            )
            if tail:
                note = f"{note}\n--- last pane ---\n{tail}"
            return TurnResult(
                text=note,
                raw_delta=vanished.last_pane,
                status="error",
                duration_ms=duration_ms,
                started_at=started_wall,
                ended_at=ended_wall,
                canonical_session_id=self.canonical_session_id(),
                tmux_name=self.tmux_name,
            )
        except Exception:
            if self.status == "busy":
                self.status = "idle"
                self.last_active_at = datetime.now(UTC)
            raise
        finally:
            self._in_flight = False

    def _send_turn(
        self,
        prompt: str,
        *,
        start: float,
        started_wall: datetime,
        timeout_s: float | None,
        on_submitted: Callable[[], None] | None = None,
    ) -> TurnResult:
        pre_snapshot = self._capture_resilient()

        # 权威完成探针（如 claude 的 transcript JSONL）。在提交前先读一次取 baseline
        # marker：常驻多轮会话里，文件尾此刻仍是上一轮的 end_turn，本轮答完时 marker
        # 会推进，据此区分「答完的是本轮」而非误采上一轮残留。
        probe = self.driver.completion_probe
        baseline_marker: str | None = None
        if probe is not None:
            with contextlib.suppress(Exception):
                pre = probe(self)
                baseline_marker = pre.marker if pre else None

        try:
            with self.submit_guard():
                try:
                    self.driver.submit(self, prompt)
                finally:
                    self.consume_cold_start_exemption()
        except subprocess.CalledProcessError:
            # 投喂本身退非零：会话若已消失，与轮询期消失同等处理；仍活着说明是别的
            # tmux 故障，原样上抛不掩盖。
            if self.is_alive():
                raise
            raise _SessionVanished(self._last_pane or "", self._last_pane is not None) from None

        if on_submitted is not None:
            with contextlib.suppress(Exception):
                on_submitted()

        return self._poll_turn_completion(
            prompt,
            start=start,
            started_wall=started_wall,
            timeout_s=timeout_s,
            pre_snapshot=pre_snapshot,
            baseline_marker=baseline_marker,
        )

    def _poll_turn_completion(
        self,
        prompt: str,
        *,
        start: float,
        started_wall: datetime,
        timeout_s: float | None,
        pre_snapshot: str,
        baseline_marker: str | None,
    ) -> TurnResult:
        probe = self.driver.completion_probe
        # 轮询直到本轮答完 / 撞上 needs_input 门（认证墙、权限门、澄清门）/ 超时。
        needs_input = self.driver.needs_input_signal
        # ok 判定：有探针时优先采信 JSONL 权威信号（marker 须推进过 baseline 才算
        # 本轮新完成）；探针不可用（返回 None / 抛错）当帧退回 pane done_signal，
        # 保证无 transcript 时与原行为一致、绝不卡死。pane 仍独占 needs_input 门。
        probe_box: dict[str, CompletionVerdict | None] = {"verdict": None}
        saw_work = False
        no_work_grace_s = _turn_no_work_grace_s() if self.driver.work_before_done else 0.0

        # 跨驱动通用 needs_input 多帧防抖与活跃 transcript 跨源抑制（#150 / #174）：
        # 提交后即锚定 transcript 进度基线；只要 transcript 仍在活跃增长或处于静默冷却窗内，
        # 以及终端处于忙碌态时，一律抑制 needs_input 并清零连击；真实阻断须连续命中 N 帧。
        ts_progress_probe = self._build_transcript_progress_probe()
        last_ts_token = ts_progress_probe()
        last_probe_marker = baseline_marker
        last_transcript_progress_at: float | None = None
        needs_input_streak = 0
        confirm_polls = _needs_input_confirm_polls()
        transcript_quiet_s = _needs_input_transcript_quiet_s()
        # 同拍共享状态：避免 _ok() 与 _needs_input_debounced() 在同一拍重复判忙或重复查库
        tick_state: dict[str, Any] = {"seq": -1, "busy": False, "progressed": False}

        def _check_transcript_progress() -> bool:
            nonlocal last_ts_token, last_transcript_progress_at, needs_input_streak
            token = ts_progress_probe()
            if token is not None and token != last_ts_token:
                last_ts_token = token
                last_transcript_progress_at = self._clock()
                needs_input_streak = 0
                return True
            return False

        def _ok(pane: str) -> bool:
            nonlocal saw_work, last_probe_marker, last_transcript_progress_at, needs_input_streak
            cur_seq = self._tick_seq
            busy_now = False
            if self.driver.is_busy is not None:
                with contextlib.suppress(Exception):
                    busy_now = bool(self.driver.is_busy(pane))
            tick_state["seq"] = cur_seq
            tick_state["busy"] = busy_now
            tick_state["progressed"] = False
            if busy_now:
                saw_work = True
                needs_input_streak = 0
            if probe is None:
                return self.driver.done_signal.matches(pane)
            try:
                verdict = probe(self)
            except Exception:
                verdict = None
            if verdict is None:
                if not self.driver.done_signal.matches(pane):
                    return False
                # 内核尚未开工（可能前置校验失败停在就绪屏）：有界观察窗口内继续等，
                # 避免把拒收误判为瞬间答完，窗口用尽后按空答收口绝不永挂。
                return not (
                    self.driver.work_before_done
                    and not saw_work
                    and (self._clock() - start) < no_work_grace_s
                )
            if verdict.marker != baseline_marker:
                saw_work = True
            if verdict.marker is not None and verdict.marker != last_probe_marker:
                last_probe_marker = verdict.marker
                last_transcript_progress_at = self._clock()
                needs_input_streak = 0
                tick_state["progressed"] = True
            if verdict.done and verdict.marker != baseline_marker:
                probe_box["verdict"] = verdict
                return True
            return False

        def _needs_input_debounced(pane: str) -> bool:
            nonlocal needs_input_streak
            assert needs_input is not None
            if tick_state["seq"] == self._tick_seq:
                busy_now = bool(tick_state["busy"])
            else:
                busy_now = False
                if self.driver.is_busy is not None:
                    with contextlib.suppress(Exception):
                        busy_now = bool(self.driver.is_busy(pane))
            if busy_now:
                needs_input_streak = 0
                return False
            if tick_state["seq"] == self._tick_seq and tick_state["progressed"]:
                return False
            if _check_transcript_progress():
                return False
            if (
                last_transcript_progress_at is not None
                and (self._clock() - last_transcript_progress_at) < transcript_quiet_s
            ):
                needs_input_streak = 0
                return False
            if not needs_input.matches(pane):
                needs_input_streak = 0
                return False
            needs_input_streak += 1
            return needs_input_streak >= confirm_polls

        outcome = self._wait_for_any(
            {
                "ok": _ok,
                **({"needs_input": _needs_input_debounced} if needs_input else {}),
            },
            timeout_s,
        )
        # 探针给出本轮 verdict 且带文本时，直接采用其权威文本（绕开读屏抠答案）。
        verdict = probe_box["verdict"]
        if outcome is None:
            # 本轮超时未收到完成或待输入信号：严禁调用 read_answer / extract 将
            # 整屏终端残片（如滚屏后的超长 prompt 片段）伪装成正式 assistant 答复。
            # 仅保留末屏快照在 raw_delta 供排障，text 诚实置空。
            pane = ""
            with contextlib.suppress(Exception):
                pane = self._capture_resilient()
            text = ""
            raw_delta = pane
        elif outcome == "ok" and verdict is not None and verdict.text is not None:
            text = verdict.text
            raw_delta = verdict.text
        # driver 提供 read_answer 时，从完成时可见 pane 直接抽答案（claude 这类
        # 固定底部输入框 + alt-screen 无 scrollback 的 TUI，通用 delta 锚点失效）；
        # 否则走通用"全 scrollback 减发送前快照"取 delta 的路径。
        elif self.driver.read_answer is not None:
            pane = self._capture_resilient()
            text = self.driver.read_answer(pane, prompt)
            raw_delta = pane
        else:
            scrollback = self._capture_resilient(full=True)
            raw_delta = _compute_delta(pre_snapshot, scrollback)
            text = self.driver.extract(raw_delta)
        duration_ms = max(0, int((self._clock() - start) * 1000))
        ended_wall = datetime.now()
        if duration_ms > 0 and ended_wall <= started_wall:
            ended_wall = started_wall + timedelta(milliseconds=duration_ms)
        if outcome is None:
            # 本轮超时（既未完成也未触发 needs_input）：绝不盲置 "idle"（否则热池与
            # 空闲回收会误以为上一轮已安全停妥，放任后续新消息直接堆进卡死/仍在跑的输入框）。
            # 优先以驱动的终端忙探针二次核实：仍在生成则保持 "busy"，否则标记 "timed_out"
            # 交由后续协调器/适配器完成态交叉校验处置。
            busy_probe = self.driver.is_busy
            pane_for_status = raw_delta
            if not pane_for_status:
                with contextlib.suppress(Exception):
                    pane_for_status = self._capture_resilient()
            if busy_probe is not None and pane_for_status and busy_probe(pane_for_status):
                self.status = "busy"
            else:
                self.status = "timed_out"
        else:
            self.status = "idle"
        self.last_active_at = datetime.now(UTC)
        status: Literal["ok", "timeout", "needs_input", "error"] = outcome or "timeout"
        # 探针可以把一轮"结束了但结束得不正常"降级（如答完却零产出，通常是鉴权失败
        # 或 provider 拒绝）。轮次确实终结了，所以轮询该停；但它 NEVER 是成功——
        # 静默返回空答案会让调用方以为一切正常，而实际上什么都没发生。
        reason_code: str | None = None
        if outcome == "ok" and verdict is not None and verdict.status != "ok":
            status = verdict.status
            reason_code = getattr(verdict, "reason_code", None)
        elif outcome == "ok" and verdict is None and not text.strip():
            # 探针不可用或未认领而退回通用 done_signal 读屏退路时，若提取正文为空：
            # 命中真实 needs_input 阻塞屏则降级为 needs_input；否则对原生转录驱动或带探针的
            # 驱动严禁以 status="ok" 放行空答案，强制降级为 error 并附诊断说明。
            pane_now = self._last_pane or raw_delta or ""
            if not pane_now:
                with contextlib.suppress(Exception):
                    pane_now = self._capture_resilient()
            if needs_input is not None and pane_now and needs_input.matches(pane_now):
                status = "needs_input"
            elif self.driver.has_native_transcript or probe is not None:
                status = "error"
                text = empty_answer_note(self.driver.agent_type, pane_now)
        return TurnResult(
            text=text,
            raw_delta=raw_delta,
            status=status,
            duration_ms=duration_ms,
            started_at=started_wall,
            ended_at=ended_wall,
            canonical_session_id=self.canonical_session_id(),
            tmux_name=self.tmux_name,
            reason_code=reason_code,
        )

    def _build_transcript_progress_probe(self) -> Callable[[], tuple[object, ...] | None]:
        """构建跨驱动通用的 transcript 活跃进度探针（零 agent 分支，#150 / #174）。

        优先调用 ``TranscriptSource.progress_token()`` 公共进度接口（不再反射私有 ``_resolve_path``）；
        对仅实现旧协议的自定义/替身来源回退至只读 ``path`` stat 或轻量 ``poll_once()``。
        """
        source_factory = getattr(self.driver, "transcript_source", None)
        if not callable(source_factory):
            return lambda: None
        try:
            source = source_factory(self)
        except Exception:  # noqa: BLE001 — 探测失败静默降级，不阻断主轮询
            return lambda: None
        if source is None:
            return lambda: None

        progress_fn = getattr(source, "progress_token", None)
        if callable(progress_fn):

            def _public_progress_token() -> tuple[object, ...] | None:
                try:
                    return progress_fn()
                except Exception:  # noqa: BLE001
                    return None

            return _public_progress_token

        if hasattr(source, "path"):

            def _path_attr_token() -> tuple[object, ...] | None:
                p = getattr(source, "path", None)
                if not isinstance(p, Path):
                    return None
                try:
                    st = p.stat()
                except OSError:
                    return None
                return ("file", str(p), int(st.st_size), int(st.st_mtime_ns))

            return _path_attr_token

        poll_once = getattr(source, "poll_once", None)
        if callable(poll_once):
            seek_to_end = getattr(source, "seek_to_end", None)
            if callable(seek_to_end):
                with contextlib.suppress(Exception):
                    seek_to_end()
            polled_count = 0

            def _poll_token() -> tuple[object, ...] | None:
                nonlocal polled_count
                try:
                    items = poll_once()
                except Exception:  # noqa: BLE001
                    return None
                if items:
                    polled_count += len(items)
                return ("poll", polled_count) if polled_count > 0 else None

            return _poll_token

        return lambda: None

    # ── 轮询辅助 ───────────────────────────────────────────────────
    def _wait_for(
        self, predicate: Callable[[str], bool], timeout_s: float | None, *, colors: bool = False
    ) -> bool:
        """轮询 pane 直到 predicate 命中或超时；命中返回 True，超时 False。"""
        return self._wait_for_any({"hit": predicate}, timeout_s, colors=colors) == "hit"

    def _wait_for_any(
        self,
        predicates: dict[str, Callable[[str], bool]],
        timeout_s: float | None,
        *,
        colors: bool = False,
    ) -> str | None:
        """轮询 pane，命中任一 predicate 返回其 key；超时返回 None。

        同屏多个命中时按 predicates 的插入顺序取第一个（done 优先于 needs_input）。

        ``timeout_s`` 为 None 或 <=0 → **不设墙钟上限**，一直轮询到某个 predicate
        命中，或会话消失（``_capture_resilient`` 抛 _SessionVanished）为止。等待不是
        空转：每拍都在读屏，会话真死了当拍就会被发现，NEVER 变成静默挂起。

        ``colors`` 传给读屏：等就绪那一路由 driver 声明是否要吃带颜色的 pane
        （``ready_signal_ansi``），其余轮询（完成 / needs_input）照旧不带。
        """
        deadline = None if timeout_s is None or timeout_s <= 0 else self._clock() + timeout_s
        try:
            while True:
                pane = self._capture_resilient(colors=colors)
                self._tick_seq += 1
                self._tick_pane = pane
                self._tick_transcript_token = None
                for key, predicate in predicates.items():
                    if predicate(pane):
                        return key
                if deadline is not None and self._clock() >= deadline:
                    return None
                self._sleep(self._poll_interval_s)
        finally:
            self._tick_pane = None
            self._tick_transcript_token = None


class SessionLauncher:
    """调用方入口：按 agent_type 加载 driver、开会话、跑一轮。"""

    def __init__(
        self,
        *,
        runner: TmuxRunner | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._runner = runner
        self._sleep = sleep

    def open_session(
        self,
        agent_type: str,
        session_id: str,
        cwd: str,
        *,
        native_session_id: bool = False,
        conv_key: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        tmux_target: str | None = None,
    ) -> TmuxAgentSession:
        driver = load_driver(agent_type)
        extra_kwargs: dict[str, Any] = {}
        if self._sleep is not None:
            extra_kwargs["sleep"] = self._sleep
        session = TmuxAgentSession(
            session_id=session_id,
            driver=driver,
            cwd=cwd,
            native_session_id=native_session_id,
            conv_key=conv_key,
            env=env,
            model=model,
            runner=self._runner,
            tmux_target=tmux_target,
            **extra_kwargs,
        )
        session.open()
        return session

    def run(
        self,
        prompt: str,
        *,
        agent_type: str,
        session_id: str,
        cwd: str,
        native_session_id: bool = False,
        conv_key: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        keep_alive: bool = False,
        timeout_s: float | None = None,
        tmux_target: str | None = None,
        persist_turn: bool = False,
        source: SessionSource | str = "terminal",
    ) -> TurnResult:
        """开会话（或复用）→ 投喂一轮 → 取归一化结果。

        Phase 1 无 warm pool，默认每次开新会话并在结束后 kill；keep_alive=True
        时保活会话供后续复用（Phase 3 warm pool 的雏形）。

        ``timeout_s`` 缺省 None = 本轮不设时间上限（见 ``TmuxAgentSession.send``）。
        ``tmux_target`` 给定时 agent 借住在那个已有的 tmux 会话里跑，结束后只请它退场，
        会话本身留着（见 ``TmuxAgentSession.tmux_target``）。
        ``persist_turn=True`` 时走统一持久化单出口 ``persist_turn_result``：具备原生
        持久化转录的驱动不生成合成 ``tmux://`` 双轨目录，无原生转录驱动强制复用唯一
        规范会话编号落盘。
        """
        session = self.open_session(
            agent_type,
            session_id,
            cwd,
            native_session_id=native_session_id,
            conv_key=conv_key,
            env=env,
            model=model,
            tmux_target=tmux_target,
        )
        result: TurnResult | None = None
        try:
            result = session.send(prompt, timeout_s=timeout_s)
            if persist_turn:
                with contextlib.suppress(Exception):
                    from frago.agent_driver.transcript import persist_turn_result

                    persist_turn_result(
                        session_id=session_id,
                        agent_type=agent_type,
                        project_path=cwd,
                        user_prompt=prompt,
                        result=result,
                        native_session_id=native_session_id,
                        source=source,
                        driver=session.driver,
                    )
            return result
        finally:
            # Top-1 非派发入口占位句柄闭合：若认领到与初始占位 handle 不同的规范会话编号，立即原子收敛旧句柄。
            with contextlib.suppress(Exception):
                from frago.session.service import can_write_ontology_store, get_default_session_service

                svc = get_default_session_service()
                if can_write_ontology_store(svc):
                    real_sid = (
                        str(getattr(result, "session_id", "") or "").strip()
                        if result is not None
                        else ""
                    )
                    if real_sid and real_sid != session_id:
                        svc.reconcile_placeholder_handle(
                            handle_id=session_id,
                            canonical_session_id=real_sid,
                            agent_kernel=agent_type,
                            cwd=cwd,
                        )
                    elif not keep_alive:
                        rec = svc.get_session(session_id)
                        if rec is not None and rec.lifecycle_state in {"running", "queued"}:
                            term_st = "error" if (result is None or getattr(result, "error", None)) else "completed"
                            svc.terminate_agent_session(
                                session_id=session_id,
                                terminal_status=term_st,
                                summary="launcher_run_closed",
                            )
            if not keep_alive:
                with contextlib.suppress(Exception):
                    session.close()
