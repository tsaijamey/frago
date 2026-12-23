"""全仓统一的 tmux 命令构建器、隔离守卫、版本探测与软中断时延计算。

所有直接调用本机 ``tmux`` 二进制的模块统一经由本模块构造命令参数：
1. 100% 尊重 ``FRAGO_TMUX_SOCKET``（非空时注入 ``-L <sock>``，保证生产、容器与隔离测试视角一致）；
2. 保留 ``PYTEST_CURRENT_TEST`` 二次硬守卫（未设 ``FRAGO_TEST_REAL_STAGE=1`` 时拒绝直连真实 tmux）；
3. 统一默认命令硬超时（默认 10.0s，可由 ``FRAGO_TMUX_TIMEOUT_S`` 覆盖）；
4. 提供 ``shutil.which("tmux")`` 中文诊断前置探测、``tmux -V >= 3.0`` 版本解析与
   server ``escape-time`` 动态探测（绝不修改用户全局 tmux 配置）。
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence

DEFAULT_TMUX_TIMEOUT_S: float = 10.0
DEFAULT_ESCAPE_DELAY_FALLBACK_S: float = 0.6
MIN_ESCAPE_DELAY_S: float = 0.25
_ESCAPE_TIME_CACHE_TTL_S: float = 60.0

_VERSION_RE = re.compile(r"(\d+)\.(\d+)")

# 版本探测缓存：key = tmux 可执行文件路径（空串表示裸名）
_VERSION_CACHE: dict[str, tuple[int, int] | None] = {}
# escape-time 缓存：key = socket 名（"" 表示默认 server） -> (expires_mono, escape_time_ms | None)
_ESCAPE_TIME_CACHE: dict[str, tuple[float, int | None]] = {}


def clear_tmux_cmd_caches() -> None:
    """清空版本与 escape-time 内存缓存（主要供单元测试隔离使用）。"""
    _VERSION_CACHE.clear()
    _ESCAPE_TIME_CACHE.clear()


def tmux_command_timeout_s(default: float = DEFAULT_TMUX_TIMEOUT_S) -> float:
    """读取 tmux 子进程默认硬超时秒数（由 ``FRAGO_TMUX_TIMEOUT_S`` 覆盖）。"""
    raw = os.environ.get("FRAGO_TMUX_TIMEOUT_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return default


def resolve_tmux_socket() -> str | None:
    """返回当前生效的 ``FRAGO_TMUX_SOCKET``（空串或未设置返回 None）。"""
    sock = os.environ.get("FRAGO_TMUX_SOCKET", "").strip()
    return sock or None


def build_tmux_argv(*args: str, socket_name: str | None = None) -> list[str]:
    """统一构造 tmux 命令行参数列表，100% 尊重 ``FRAGO_TMUX_SOCKET``。

    ``tmux -V`` 为纯本地版本查询，不连接任何 server，不附加 ``-L``。
    """
    if args and args[0] == "-V":
        return ["tmux", *args]
    sock = socket_name.strip() if isinstance(socket_name, str) else (
        resolve_tmux_socket() if socket_name is None else ""
    )
    if sock:
        return ["tmux", "-L", sock, *args]
    return ["tmux", *args]


def assert_tmux_allowed(args: Sequence[str], *, native_client: bool = True) -> None:
    """``PYTEST_CURRENT_TEST`` 二次守卫：防止未授权单测穿透宿主机真实 tmux。"""
    if (
        native_client
        and os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("FRAGO_TEST_REAL_STAGE") != "1"
    ):
        raise RuntimeError(
            "TmuxAgentSession/tmux_cmd 在 PYTEST_CURRENT_TEST 下拒绝连接真实 tmux 客户端 "
            f"(args={tuple(args)!r})。请传入 fake runner 或 mock，或对容器隔离集成测试显式设置 "
            "FRAGO_TEST_REAL_STAGE=1（推荐同时指定 FRAGO_TMUX_SOCKET 或 TMUX_TMPDIR）。"
        )


def run_tmux(
    *args: str,
    timeout: float | None = None,
    check: bool = False,
    socket_name: str | None = None,
    native_client: bool = True,
) -> subprocess.CompletedProcess[str]:
    """通过统一入口执行一条 tmux 命令，带硬超时与 UTF-8 解码。"""
    assert_tmux_allowed(args, native_client=native_client)
    argv = build_tmux_argv(*args, socket_name=socket_name)
    effective_timeout = tmux_command_timeout_s() if timeout is None else timeout
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=effective_timeout,
    )


def parse_tmux_version(raw: str) -> tuple[int, int] | None:
    """解析 ``tmux -V`` 输出（如 ``tmux 3.4``、``tmux 3.6a-win32``、``tmux 2.9a``）。"""
    if not raw:
        return None
    m = _VERSION_RE.search(raw)
    if not m:
        return None
    try:
        return int(m.group(1)), int(m.group(2))
    except ValueError:
        return None


def detect_tmux_version(
    *,
    runner: Callable[[list[str]], str] | None = None,
    use_cache: bool = True,
) -> tuple[int, int] | None:
    """探测本机 tmux 主次版本号；探测失败返回 None（绝不抛异常）。"""
    if runner is not None:
        try:
            out = runner(build_tmux_argv("-V"))
        except Exception:  # noqa: BLE001
            return None
        return parse_tmux_version(out)

    exe = shutil.which("tmux") or ""
    if use_cache and exe in _VERSION_CACHE:
        return _VERSION_CACHE[exe]

    if not exe:
        return None

    parsed: tuple[int, int] | None = None
    with contextlib.suppress(Exception):
        proc = subprocess.run(
            [exe, "-V"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(5.0, tmux_command_timeout_s()),
            check=False,
        )
        if proc.returncode == 0:
            parsed = parse_tmux_version(proc.stdout or proc.stderr or "")

    if use_cache:
        _VERSION_CACHE[exe] = parsed
    return parsed


def supports_new_session_env(version: tuple[int, int] | None) -> bool:
    """判断给定 tmux 版本是否支持 ``new-session -e K=V``（tmux >= 3.0 才支持）。

    版本未知（None）时保守沿用默认行为（True），仅在明确低于 3.0 时自动降级。
    """
    if version is None:
        return True
    return version >= (3, 0)


def read_server_escape_time_ms(
    *,
    socket_name: str | None = None,
    runner: Callable[[list[str]], str] | None = None,
    use_cache: bool = True,
) -> int | None:
    """只读查询当前 tmux server 的 ``escape-time``（毫秒），绝不修改任何全局配置。"""
    sock_key = (
        socket_name.strip()
        if isinstance(socket_name, str)
        else (resolve_tmux_socket() or "")
    )
    now = time.monotonic()
    if use_cache and runner is None:
        cached = _ESCAPE_TIME_CACHE.get(sock_key)
        if cached is not None and cached[0] > now:
            return cached[1]

    raw = ""
    if runner is not None:
        with contextlib.suppress(Exception):
            raw = runner(build_tmux_argv("show-option", "-sv", "escape-time", socket_name=socket_name))
    else:
        if (
            os.environ.get("PYTEST_CURRENT_TEST")
            and os.environ.get("FRAGO_TEST_REAL_STAGE") != "1"
        ):
            return None
        with contextlib.suppress(Exception):
            proc = subprocess.run(
                build_tmux_argv("show-option", "-sv", "escape-time", socket_name=socket_name),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(3.0, tmux_command_timeout_s()),
                check=False,
            )
            if proc.returncode == 0:
                raw = proc.stdout or ""

    parsed: int | None = None
    stripped = (raw or "").strip()
    if stripped:
        # 兼容极少数老版本输出 "escape-time 500" 或纯数字 "500"
        tok = stripped.splitlines()[-1].split()[-1]
        with contextlib.suppress(ValueError):
            val = int(tok)
            if val >= 0:
                parsed = val

    if use_cache and runner is None:
        _ESCAPE_TIME_CACHE[sock_key] = (now + _ESCAPE_TIME_CACHE_TTL_S, parsed)
    return parsed


def soft_interrupt_escape_delay_s(
    *,
    socket_name: str | None = None,
    runner: Callable[[list[str]], str] | None = None,
    use_cache: bool = True,
) -> float:
    """计算软中断发送 ``Escape`` 后的安全等待秒数，适配默认 ``escape-time=500ms``。

    - 读取成功：``max(0.25, escape_time_ms / 1000.0 + 0.1)``；
    - 读取失败：保守按 ``0.6s``（可安全越过默认 500ms 窗口，防止 ``Escape`` + ``C-c`` 合并成 ``M-C-c``）。
    """
    ms = read_server_escape_time_ms(
        socket_name=socket_name,
        runner=runner,
        use_cache=use_cache,
    )
    if ms is None:
        return DEFAULT_ESCAPE_DELAY_FALLBACK_S
    return max(MIN_ESCAPE_DELAY_S, ms / 1000.0 + 0.1)


__all__ = [
    "DEFAULT_ESCAPE_DELAY_FALLBACK_S",
    "DEFAULT_TMUX_TIMEOUT_S",
    "MIN_ESCAPE_DELAY_S",
    "assert_tmux_allowed",
    "build_tmux_argv",
    "clear_tmux_cmd_caches",
    "detect_tmux_version",
    "parse_tmux_version",
    "read_server_escape_time_ms",
    "resolve_tmux_socket",
    "run_tmux",
    "soft_interrupt_escape_delay_s",
    "supports_new_session_env",
    "tmux_command_timeout_s",
]
