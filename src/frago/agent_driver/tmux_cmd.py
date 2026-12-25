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
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence

DEFAULT_TMUX_TIMEOUT_S: float = 10.0
DEFAULT_ESCAPE_DELAY_FALLBACK_S: float = 0.6
MIN_ESCAPE_DELAY_S: float = 0.25
_ESCAPE_TIME_CACHE_TTL_S: float = 60.0
DEFAULT_CAPTURE_BATCH_SIZE: int = 8

_VERSION_RE = re.compile(r"(\d+)\.(\d+)")
_ORIG_SHUTIL_WHICH = shutil.which

# Read-only tmux subcommands that never spawn a persistent tmux server daemon.
_READONLY_TMUX_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "-V",
        "list-sessions",
        "list-panes",
        "capture-pane",
        "display-message",
        "has-session",
        "show-option",
    }
)

# 可执行文件绝对路径缓存：(PATH_env_str) -> resolved_path_or_bare
_TMUX_EXE_CACHE_PATH_ENV: str | None = None
_TMUX_EXE_CACHE_VAL: str | None = None

# 版本探测缓存：key = tmux 可执行文件路径（空串表示裸名）
_VERSION_CACHE: dict[str, tuple[int, int] | None] = {}
# escape-time 缓存：key = socket 名（"" 表示默认 server） -> (expires_mono, escape_time_ms | None)
_ESCAPE_TIME_CACHE: dict[str, tuple[float, int | None]] = {}


def clear_tmux_cmd_caches() -> None:
    """清空可执行路径、版本与 escape-time 内存缓存（主要供单元测试隔离使用）。"""
    global _TMUX_EXE_CACHE_PATH_ENV, _TMUX_EXE_CACHE_VAL
    _TMUX_EXE_CACHE_PATH_ENV = None
    _TMUX_EXE_CACHE_VAL = None
    _VERSION_CACHE.clear()
    _ESCAPE_TIME_CACHE.clear()


def resolve_tmux_executable() -> str:
    """返回缓存的 ``tmux`` 绝对路径（未安装时优雅退回裸名 ``"tmux"``）。

    在 POSIX/macOS 上向 ``subprocess`` 传入绝对路径是命中 ``os.posix_spawn`` 的前提
    （``os.path.dirname(executable)`` 必须非空）。按 ``PATH`` 环境变量缓存结果，
    测试若 monkeypatch 了 ``shutil.which`` 则自动绕过缓存。
    """
    global _TMUX_EXE_CACHE_PATH_ENV, _TMUX_EXE_CACHE_VAL
    can_cache = shutil.which == _ORIG_SHUTIL_WHICH
    path_env = os.environ.get("PATH", "")
    if can_cache and path_env == _TMUX_EXE_CACHE_PATH_ENV and _TMUX_EXE_CACHE_VAL is not None:
        return _TMUX_EXE_CACHE_VAL
    resolved = shutil.which("tmux") or "tmux"
    if can_cache:
        _TMUX_EXE_CACHE_PATH_ENV = path_env
        _TMUX_EXE_CACHE_VAL = resolved
    return resolved


def is_readonly_tmux_args(args: Sequence[str]) -> bool:
    """判断给定 tmux 子命令参数（含 `;` 串接批处理）是否全部属于只读无守护启动命令。"""
    if not args:
        return False
    expect_cmd = True
    saw_cmd = False
    for tok in args:
        if tok == ";":
            expect_cmd = True
            continue
        if expect_cmd:
            if tok not in _READONLY_TMUX_SUBCOMMANDS:
                return False
            saw_cmd = True
            expect_cmd = False
    return saw_cmd


def should_use_macos_posix_spawn(argv: Sequence[str], *, readonly: bool = False) -> bool:
    """判断是否应通过 ``close_fds=False`` 触发 macOS ``os.posix_spawn`` 以彻底绕开 ``__fork``。

    背景：macOS Python 3.14 中 ``subprocess._HAVE_POSIX_SPAWN_CLOSEFROM`` 为 ``False``，
    默认 ``close_fds=True`` 会迫使所有 ``subprocess.run()`` 退回 ``__fork()`` 并在多线程下
    撞击 ``libsystem_malloc`` 全局锁 ``_xzm_foreach_lock``。
    由于 Python PEP 446 与 SQLite3/libuv 打开的全部常驻文件描述符均原生带有 ``FD_CLOEXEC=1``，
    对短命只读查询命令（绝不派生常驻 tmux server）且已解析出绝对路径的 ``argv``，在 macOS
    下启用 ``close_fds=False`` 可由内核直接执行 ``posix_spawn`` 并在 ``exec`` 时原子关闭全部
    ``CLOEXEC`` 句柄。
    """
    if not readonly or sys.platform != "darwin":
        return False
    if not getattr(subprocess, "_USE_POSIX_SPAWN", False):
        return False
    if getattr(subprocess, "_HAVE_POSIX_SPAWN_CLOSEFROM", False):
        # 平台原生支持 POSIX_SPAWN_CLOSEFROM 时，默认 close_fds=True 即可直接走 posix_spawn
        return False
    return bool(argv) and bool(os.path.dirname(argv[0]))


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
    """统一构造 tmux 命令行参数列表，解析缓存绝对路径并 100% 尊重 ``FRAGO_TMUX_SOCKET``。

    ``tmux -V`` 为纯本地版本查询，不连接任何 server，不附加 ``-L``。
    """
    exe = resolve_tmux_executable()
    if args and args[0] == "-V":
        return [exe, *args]
    sock = socket_name.strip() if isinstance(socket_name, str) else (
        resolve_tmux_socket() if socket_name is None else ""
    )
    if sock:
        return [exe, "-L", sock, *args]
    return [exe, *args]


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
    """通过统一入口执行一条 tmux 命令，带硬超时与 UTF-8 解码（只读命令在 macOS 走 posix_spawn）。"""
    assert_tmux_allowed(args, native_client=native_client)
    argv = build_tmux_argv(*args, socket_name=socket_name)
    effective_timeout = tmux_command_timeout_s() if timeout is None else timeout
    use_posix = should_use_macos_posix_spawn(argv, readonly=is_readonly_tmux_args(args))
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=effective_timeout,
        close_fds=not use_posix,
    )


def run_tmux_readonly(
    *args: str,
    timeout: float | None = None,
    check: bool = False,
    socket_name: str | None = None,
    native_client: bool = True,
) -> subprocess.CompletedProcess[str]:
    """执行只读 tmux 查询命令（严格限定无副作用查询并在 macOS 上优先走 ``os.posix_spawn``）。"""
    if not is_readonly_tmux_args(args):
        raise ValueError(f"run_tmux_readonly refused non-readonly tmux args: {args!r}")
    return run_tmux(
        *args,
        timeout=timeout,
        check=check,
        socket_name=socket_name,
        native_client=native_client,
    )


def _parse_batched_pane_output(
    stdout: str,
    batch: Sequence[str],
    sentinel_prefix: str,
    end_marker: str,
) -> tuple[dict[str, str], list[str]]:
    """按精确行锚哨兵切分批处理 ``capture-pane`` 输出，返回 ``(已完整解析字典, 需回退列表)``。"""
    markers = [f"{sentinel_prefix}{name}__" for name in batch]
    expected_next = [*markers[1:], end_marker]

    lines = stdout.splitlines(keepends=True)
    positions: dict[str, int] = {}
    for idx, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        if stripped.startswith(sentinel_prefix) and stripped not in positions:
            positions[stripped] = idx

    parsed: dict[str, str] = {}
    missing: list[str] = []
    for name, start_m, end_m in zip(batch, markers, expected_next, strict=True):
        s_idx = positions.get(start_m)
        e_idx = positions.get(end_m)
        if s_idx is not None and e_idx is not None and e_idx > s_idx:
            parsed[name] = "".join(lines[s_idx + 1 : e_idx])
        else:
            missing.append(name)
    return parsed, missing


def capture_panes_batch(
    names: Sequence[str],
    *,
    batch_size: int = DEFAULT_CAPTURE_BATCH_SIZE,
    timeout: float | None = None,
    socket_name: str | None = None,
    native_client: bool = True,
    runner: Callable[[list[str]], tuple[int, str]] | None = None,
) -> dict[str, str]:
    """批量抓取多个 tmux 会话窗格内容，将 N 次并发子进程压缩为 ``ceil(N / batch_size)`` 次串行调用。

    使用随机唯一哨兵行（``display-message -p``）加尾哨兵界定各窗格起止边界；若批次中某个会话
    在查询间隙退出导致 ``tmux`` 提前中止余下命令，仅对未完整界定的会话逐条回退单次抓取，
    兼顾极致吞吐与零丢窗格/零串行污染。
    """
    unique_names = list(dict.fromkeys(n for n in names if isinstance(n, str) and n))
    if not unique_names:
        return {}

    def _exec(cmd_args: list[str]) -> tuple[int, str]:
        if runner is not None:
            return runner(build_tmux_argv(*cmd_args, socket_name=socket_name))
        try:
            proc = run_tmux_readonly(
                *cmd_args,
                timeout=timeout,
                check=False,
                socket_name=socket_name,
                native_client=native_client,
            )
            return proc.returncode, proc.stdout
        except (OSError, subprocess.SubprocessError):
            return 1, ""

    if len(unique_names) == 1:
        n = unique_names[0]
        rc, out = _exec(["capture-pane", "-p", "-e", "-t", n])
        return {n: out if rc == 0 else ""}

    chunk_size = max(1, int(batch_size))
    result: dict[str, str] = {}
    token = secrets.token_hex(6)
    sentinel_prefix = f"__FRAGO_SEP_{token}_"
    end_marker = f"{sentinel_prefix}END__"

    for start in range(0, len(unique_names), chunk_size):
        batch = unique_names[start : start + chunk_size]
        if len(batch) == 1:
            n = batch[0]
            rc, out = _exec(["capture-pane", "-p", "-e", "-t", n])
            result[n] = out if rc == 0 else ""
            continue

        cmd_args: list[str] = []
        for idx, n in enumerate(batch):
            if idx > 0:
                cmd_args.append(";")
            cmd_args.extend(["display-message", "-p", f"{sentinel_prefix}{n}__"])
            cmd_args.extend([";", "capture-pane", "-p", "-e", "-t", n])
        cmd_args.extend([";", "display-message", "-p", end_marker])

        rc, stdout = _exec(cmd_args)
        parsed, missing = _parse_batched_pane_output(
            stdout, batch, sentinel_prefix, end_marker
        )
        result.update(parsed)

        # 若批次内某个会话中途消失导致 tmux 提前中止剩余链条，逐条补抓未完成项（仍保持串行无并发 fork）
        if rc != 0 or missing:
            for m_name in missing:
                s_rc, s_out = _exec(["capture-pane", "-p", "-e", "-t", m_name])
                result[m_name] = s_out if s_rc == 0 else ""

    return result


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
    "DEFAULT_CAPTURE_BATCH_SIZE",
    "DEFAULT_ESCAPE_DELAY_FALLBACK_S",
    "DEFAULT_TMUX_TIMEOUT_S",
    "MIN_ESCAPE_DELAY_S",
    "assert_tmux_allowed",
    "build_tmux_argv",
    "capture_panes_batch",
    "clear_tmux_cmd_caches",
    "detect_tmux_version",
    "is_readonly_tmux_args",
    "parse_tmux_version",
    "read_server_escape_time_ms",
    "resolve_tmux_executable",
    "resolve_tmux_socket",
    "run_tmux",
    "run_tmux_readonly",
    "should_use_macos_posix_spawn",
    "soft_interrupt_escape_delay_s",
    "supports_new_session_env",
    "tmux_command_timeout_s",
]
