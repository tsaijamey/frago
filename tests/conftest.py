"""Global test fixtures for frago."""
import asyncio
import builtins
import contextlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from frago.env_registry import test_scrub_env

# The CLI refuses to run from the source checkout (frago.server.launch_guard),
# but the suite necessarily does exactly that: it lives in the repo, runs in the
# repo venv, and drives the top-level callback through click's CliRunner. This
# is the guard's one sanctioned bypass.
os.environ.setdefault("FRAGO_ALLOW_CHECKOUT_CLI", "1")


# ============================================================
# 真人数据防护：重定向 + 守门人
#
# 20260725 事故：给 agent_core 写单元测试时，用例里一句「存一份配置再读回来」
# 把真人的 ~/.frago/config.json 覆盖成了空白默认值，近一个月的任务渠道、
# 主代理常驻会话、桌宠守护声明全部丢失，只能从历史会话转录里捞回 6/26 的版本。
#
# 根因不是粗心：`mock_home` 只打桩 Path.home()，而模块里那些
# `X_PATH = Path.home() / ".frago" / ...` 常量在 import 期就已算成绝对路径，
# 之后改 Path.home() 对它们无效。当晚那个会话恰恰先查了 conftest、
# 确认 mock_home 是套件惯例、然后才用的它 —— 是文档级误导，不是失误。
#
# 两道防护都 autouse，测试作者无需知道这个坑存在：
#   _redirect_protected_paths —— 把所有指向真人数据位置的模块级 Path 常量
#       改指到本用例的 tmp_path 镜像下。动态扫描而非硬编码名单，
#       将来新增同类常量自动被覆盖。
#   _guard_protected_writes —— 兜底。万一有常量漏网（例如函数内部现算的路径），
#       任何落到真人数据位置的写/删动作当场炸掉并指名道姓，
#       NEVER 让它静默写成功。
#
# 只拦写与删，不拦读 —— 读不毁数据，且少数用例确实要读真实布局。
# ============================================================

# conftest 在任何 Path.home() 打桩之前加载，此刻取到的必定是真身。
_REAL_HOME = Path.home()


def _import_all_frago_modules() -> None:
    """套件加载期把 frago 全部子模块导进来，让下面那张网变密。

    重定向靠扫 sys.modules 工作，只能改到「已经导入」的模块。而产品代码里
    大量路径常量所在的模块是函数内部才 import 的（为避免循环依赖），
    等某个用例执行到那一行才进 sys.modules —— 那时 autouse fixture 早跑完了,
    常量仍指着真人的家目录。先全量导入，扫描才盖得全。
    """
    import importlib
    import pkgutil

    import frago

    for mod in pkgutil.walk_packages(frago.__path__, prefix="frago."):
        # 导不进来的模块（缺可选依赖等）也不会在用例里被用到，跳过即可。
        with contextlib.suppress(Exception):
            importlib.import_module(mod.name)


_import_all_frago_modules()

# 真人数据位置。仓库自身在 ~/Repos 下，不在此列，所以不会误伤 repo 内的读写。
_PROTECTED_PATHS = (
    _REAL_HOME / ".frago",
    _REAL_HOME / ".claude",
    _REAL_HOME / ".claude.json",
    _REAL_HOME / ".local" / "share" / "opencode",
    # codex 的配置三端共用（CLI / ChatGPT 桌面版 / VS Code 扩展）。20260930 事故：
    # codex 驱动接上 profile 写入后，一条激活用例把测试密钥写进了真人的
    # ~/.codex/config.toml——codex 家目录是运行期现算的，上面的常量重定向罩不住。
    _REAL_HOME / ".codex",
    # agy 的全局配置与 hook 注册（~/.gemini/config/hooks.json、~/.gemini/antigravity-cli/settings.json）
    # 同样是函数内按 Path.home() 现算路径，必须由守门人兜底拦截。
    _REAL_HOME / ".gemini",
)


def _is_protected(target) -> bool:
    """target 是否落在真人数据位置内（含位置本身）。"""
    try:
        p = Path(target)
        if not p.is_absolute():
            p = Path.cwd() / p
    except (TypeError, ValueError):
        return False
    return any(p == base or base in p.parents for base in _PROTECTED_PATHS)


def pytest_configure(config: pytest.Config) -> None:
    """注册 real_agent 标记，允许显式授权的集成测试跳过子进程硬总闸。"""
    config.addinivalue_line(
        "markers",
        "real_agent: 显式允许启动真实 tmux 或外部 CLI Agent 进程（需配合容器隔离）",
    )


def clean_frago_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """白名单式清空 env_registry 中全部 test_policy='scrub' 的环境变量。

    供测试夹具复用，彻底取代各测试文件里手工抄写的 delenv 黑名单。
    """
    for key in test_scrub_env():
        monkeypatch.delenv(key, raising=False)


def clean_frago_env_dict(env: dict[str, str]) -> dict[str, str]:
    """原地清空字典中全部 test_policy='scrub' 的环境变量，并返回该字典。"""
    for key in test_scrub_env():
        env.pop(key, None)
    return env


# 禁止在未授权单测中真实拉起的外部 CLI Agent 与 tmux 二进制名（小写 basename）。
_BLOCKED_SPAWN_BINARIES = frozenset(
    {
        "tmux",
        "codex",
        "claude",
        "agy",
        "antigravity-cli",
        "opencode",
        "frago-core",
    }
)
_SHELL_BINARIES = frozenset({"sh", "bash", "zsh", "dash"})
_SHELL_CMD_SEGMENT_RE = re.compile(
    r"(?:^|[;&|(\n]|\&\&|\|\|)\s*(?:env\s+(?:-\S+\s+)*)?(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*)\s+)*([^\s;&|()]+)"
)


def _command_parts(args) -> list[str]:
    """把 subprocess / exec / spawn 的 args 归一化为字符串列表。"""
    if isinstance(args, (str, bytes, os.PathLike)):
        text = os.fsdecode(args)
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()
    if isinstance(args, (list, tuple)):
        return [os.fsdecode(a) for a in args]
    return []


def _normalize_exe_name(token: str) -> str:
    base = Path(token.replace("\\", "/")).name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _is_in_allowed_temp_root(token: str, allowed_temp_root: Path | None) -> bool:
    """仅当 token 显式指向当前用例 tmp_path 内的假桩可执行文件时返回 True。

    使用 resolve() 防止符号链接逃逸到真实系统/用户二进制（如 ~/.frago/bin/frago-core）。
    """
    if allowed_temp_root is None or not token:
        return False
    if "/" not in token and "\\" not in token:
        return False
    try:
        candidate = Path(token)
        if not candidate.is_absolute():
            return False
        resolved = candidate.resolve()
        return resolved.is_relative_to(allowed_temp_root)
    except (OSError, ValueError):
        return False


def _detect_blocked_spawn(args, *, allowed_temp_root: Path | None = None) -> str | None:
    """若命令行试图真实启动 tmux 或外部 CLI Agent，返回命中的目标名；常规命令返回 None。"""
    parts = _command_parts(args)
    if not parts:
        return None
    idx = 0
    # 跳过前导 env K=V 包装
    if _normalize_exe_name(parts[idx]) == "env":
        idx += 1
        while idx < len(parts) and ("=" in parts[idx] or parts[idx].startswith("-")):
            idx += 1
        if idx >= len(parts):
            return None

    raw_exe = parts[idx]
    exe = _normalize_exe_name(raw_exe)
    if _is_in_allowed_temp_root(raw_exe, allowed_temp_root):
        return None
    if exe == "frago-core":
        # 放行纯离线无副作用的规则引擎与无状态加解密子命令（不启会话、不碰 tmux、不写宿主机库），
        # 保持对裸 ``frago-core --version`` / ``frago-core --resume`` 等未 mock 调用的拦截。
        rest = parts[idx + 1 :]
        if rest and (
            rest[0] in ("hooks", "hook", "whisper-crypto", "--engine", "--match-only", "--list-events", "--validate")
            or any(flag in rest for flag in ("--match-only", "--engine", "--list-events"))
        ):
            return None
    if exe in _BLOCKED_SPAWN_BINARIES:
        return exe

    # 检查 sh/bash -c "<脚本>" 包裹形态；仅匹配命令位置，不误拦 git/ps 等常规命令参数
    if exe in _SHELL_BINARIES and idx + 2 < len(parts):
        for flag_pos in range(idx + 1, len(parts) - 1):
            flag = parts[flag_pos]
            if flag == "-c" or (flag.startswith("-") and not flag.startswith("--") and "c" in flag[1:]):
                script = parts[flag_pos + 1]
                for m in _SHELL_CMD_SEGMENT_RE.finditer(script):
                    cand_raw = m.group(1)
                    if _is_in_allowed_temp_root(cand_raw, allowed_temp_root):
                        continue
                    cand = _normalize_exe_name(cand_raw)
                    if cand in _BLOCKED_SPAWN_BINARIES:
                        return f"{exe} -c ... {cand}"
                break
    return None


@pytest.fixture(autouse=True)
def _scrub_registered_env(monkeypatch):
    """白名单式「先清后填」：每个用例启动前自动清空所有已登记的污染敏感变量。

    防止外层宿主会话残留的 FRAGO_CLI_AGENT=agy、CLAUDECODE=1、CODEX_SANDBOX=1、
    FRAGO_EMPLOYEE_ID、FRAGO_CLONE_DEPTH、FRAGO_SESSION_ID、FRAGO_TEST_* 等变量
    静默穿透进单测（2026-12-23 单测穿透事故根因）。
    """
    clean_frago_env(monkeypatch)


@pytest.fixture(autouse=True)
def _guard_real_agent_and_tmux_spawn(request, tmp_path, monkeypatch):
    """全局子进程启动硬总闸：阻断未授权单测真实启动 tmux 或外部 CLI Agent。

    放行条件（满足其一）：
    1. 用例显式标记 ``@pytest.mark.real_agent``；
    2. 环境显式设置 ``FRAGO_TEST_REAL_STAGE=1``；
    3. 被执行的可执行文件是显式绝对路径且 resolve 后严格位于当前用例的 ``tmp_path`` 内的假桩脚本。

    常规无害只读系统命令（如 ``git``、``ps``、``ls``、``python``）一律放行，
    确保不误拦 ``_get_process_start_time`` 等辅助调用。
    """
    if request.node.get_closest_marker("real_agent") is not None:
        return
    if os.environ.get("FRAGO_TEST_REAL_STAGE") == "1":
        return

    allowed_temp_root = tmp_path.resolve()

    # 阻断未授权单测经 session.storage._live_tmux_session_ids() / tmux_sessions_service._tmux()
    # 静默探测宿主机真实 tmux，同时保留单测自行 monkeypatch 覆盖能力。
    with contextlib.suppress(Exception):
        import frago.session.storage as _session_storage

        monkeypatch.setattr(_session_storage, "_live_tmux_session_ids", lambda: set())
    with contextlib.suppress(Exception):
        from frago.server.services import tmux_sessions_service as _tss

        monkeypatch.setattr(_tss, "_tmux", lambda *args, **kwargs: "")

    def _reject(target_name: str, cmd_args) -> None:
        raise RuntimeError(
            f"测试 {request.node.nodeid} 试图未经授权真实启动外部进程 [{target_name}]：{cmd_args!r}\n"
            f"这会穿透宿主机 tmux server 或真实 CLI Agent 会话库（2026-12-23 事故防线）。\n"
            f"请改用 fake runner / mock subprocess，或对确需真实进程的容器集成测试显式标注 "
            f"@pytest.mark.real_agent / 设置 FRAGO_TEST_REAL_STAGE=1。"
        )

    orig_run = subprocess.run
    orig_popen = subprocess.Popen

    def _guarded_run(*args, **kwargs):
        cmd_args = kwargs.get("args", args[0] if args else None)
        hit = _detect_blocked_spawn(cmd_args, allowed_temp_root=allowed_temp_root)
        if hit is not None:
            _reject(hit, cmd_args)
        return orig_run(*args, **kwargs)

    class _GuardedPopen(orig_popen):
        """保持 subprocess.Popen 为类（兼容 isinstance(proc, subprocess.Popen)）的同时拦截非法子进程。"""

        def __init__(self, *args, **kwargs):
            cmd_args = kwargs.get("args", args[0] if args else None)
            hit = _detect_blocked_spawn(cmd_args, allowed_temp_root=allowed_temp_root)
            if hit is not None:
                _reject(hit, cmd_args)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _guarded_run)
    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)

    for fn_name in ("execv", "execve", "execvp", "execvpe"):
        orig_fn = getattr(os, fn_name, None)
        if orig_fn is None:
            continue

        def _make_exec_guard(_orig, _name):
            def _guarded(file, args, *rest):
                hit = _detect_blocked_spawn(
                    [file], allowed_temp_root=allowed_temp_root
                ) or _detect_blocked_spawn(args, allowed_temp_root=allowed_temp_root)
                if hit is not None:
                    _reject(f"{_name}:{hit}", (file, args))
                return _orig(file, args, *rest)

            return _guarded

        monkeypatch.setattr(os, fn_name, _make_exec_guard(orig_fn, fn_name))

    for fn_name in ("execl", "execle", "execlp", "execlpe"):
        orig_fn = getattr(os, fn_name, None)
        if orig_fn is None:
            continue

        def _make_execl_guard(_orig, _name):
            def _guarded(file, *args):
                hit = _detect_blocked_spawn(
                    [file], allowed_temp_root=allowed_temp_root
                ) or _detect_blocked_spawn(args, allowed_temp_root=allowed_temp_root)
                if hit is not None:
                    _reject(f"{_name}:{hit}", (file, args))
                return _orig(file, *args)

            return _guarded

        monkeypatch.setattr(os, fn_name, _make_execl_guard(orig_fn, fn_name))

    for fn_name in ("spawnv", "spawnve", "spawnvp", "spawnvpe"):
        orig_fn = getattr(os, fn_name, None)
        if orig_fn is None:
            continue

        def _make_spawn_guard(_orig, _name):
            def _guarded(mode, file, args, *rest):
                hit = _detect_blocked_spawn(
                    [file], allowed_temp_root=allowed_temp_root
                ) or _detect_blocked_spawn(args, allowed_temp_root=allowed_temp_root)
                if hit is not None:
                    _reject(f"{_name}:{hit}", (file, args))
                return _orig(mode, file, args, *rest)

            return _guarded

        monkeypatch.setattr(os, fn_name, _make_spawn_guard(orig_fn, fn_name))

    for fn_name in ("spawnl", "spawnle", "spawnlp", "spawnlpe"):
        orig_fn = getattr(os, fn_name, None)
        if orig_fn is None:
            continue

        def _make_spawnl_guard(_orig, _name):
            def _guarded(mode, file, *args):
                hit = _detect_blocked_spawn(
                    [file], allowed_temp_root=allowed_temp_root
                ) or _detect_blocked_spawn(args, allowed_temp_root=allowed_temp_root)
                if hit is not None:
                    _reject(f"{_name}:{hit}", (file, args))
                return _orig(mode, file, *args)

            return _guarded

        monkeypatch.setattr(os, fn_name, _make_spawnl_guard(orig_fn, fn_name))


@pytest.fixture(autouse=True)
def _redirect_real_home(tmp_path, monkeypatch):
    """把这一用例的家目录整个挪到临时目录：`HOME` 一改，运行期现算的路径跟着走。

    上面那道 `_redirect_protected_paths` 只管得住 import 期算死的 Path 常量，
    管不住运行期现算的路径——最要命的一处是内核自己：`frago-core` 的会话记录根目录
    （`~/.frago/coreagent/sessions/<工作目录编码>/<编号>.jsonl`）由它按 `HOME` 现算
    （内核侧 `rules::home_dir()`，只认 `HOME` / `USERPROFILE` / `HOMEDRIVE+HOMEPATH`，
    没有别的覆写口）。

    后果实测过（20261113）：用例里出现「用假编号拉一轮内核」的动作时，`frago-core`
    这个子进程不受 pytest 里任何打桩管辖，它照 `HOME` 把会话写进真人的 `~/.frago`。
    11-11 清过一次现场，11-13 又被同一批用例重新造了出来。

    改 `HOME` 是唯一一处能同时盖住「父进程现算路径」与「子进程」的口子，且不动产品代码：
    内核读的就是这台机器上用户的家在哪，把答案换成临时目录，它自然落在临时目录。
    既有先例：`tests/unit/files/conftest.py` 与
    `tests/unit/server/test_workbench_employee_cwd.py` 都走这一手，理由相同。

    家目录一挪，`git commit` 也就读不到真人的 `~/.gitconfig` 了。用例里 `git init` 建临时
    仓库再提交时，git 会以「Author identity unknown」退出 128，用例挂在与被测行为无关的
    这一步上。给这一轮补上身份——照 `tests/unit/cli/test_server_command_reinstall.py`
    里那个建仓库的辅助函数，同一组变量。
    """
    fake_home = tmp_path / "_fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "frago tests")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "tests@frago.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "frago tests")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "tests@frago.invalid")


@pytest.fixture(autouse=True)
def _pin_agent_kernel_availability(monkeypatch):
    """默认槽位解析时看到的「本机内核可用性表」一律钉成可用。

    这张表读的是这台机器的真实状况：``~/.frago/bin`` 下那个内核二进制在不在、
    ``profiles.json`` 里有没有给 CoreAgent 绑一条连接。而上面那个 autouse fixture
    已经把 ``HOME`` 挪到了临时目录——真实状况在这套件里本来就不成立，探测结果一律是
    「没装、没连接」。

    2026-12-01 起，「解析命中的默认内核不可用」是一条**会拦住启动**的判据（见
    ``frago.ontology.projectors.project_role_kernel_decision``）：默认内核失效时不再
    静默换一家，而是当场报错。不钉住的话，任何一条不点名内核的启动路径都会撞上
    「默认内核不可用」而失败，挂在与被测行为无关的一步上——测排程的用例因为这台机器
    没装内核而红，读的人查不出真因。

    **钉的是那张表（``kernel_availability_map``），不是底下的 ``core_installed``。**
    ``core_installed`` 自己有独立用例（``tests/unit/init/test_agent_core.py`` 验空 HOME
    与 PATH 里找不到可执行文件时判为没装、``tests/unit/server/test_cli_agents_settings.py``
    验按探测结果排序）。把判据本身换成常量，等于把那些用例要验的事实先抹掉，它们会以
    「断言没装却得到装了」的形式红掉——而被测逻辑一点没错。

    要验「默认内核失效」那条路的用例，只需 monkeypatch ``agent_core.core_installed`` 或
    ``agent_core.coreagent_connection_missing`` 任一底层判据；一旦检测到任一判据被改写，
    这里自动委派回原始 ``kernel_availability_map`` 真实计算可用性表，避免屏蔽用例打桩。
    """
    from frago.init import agent_core
    from frago.init.models import known_agent_cores
    from frago.ontology.runtime import KERNEL_READY

    _orig_map = agent_core.kernel_availability_map
    _orig_installed = agent_core.core_installed
    _orig_missing = agent_core.coreagent_connection_missing

    def _pinned_missing() -> bool:
        return False

    def _pinned_map() -> dict[str, str]:
        if (
            agent_core.core_installed is _orig_installed
            and agent_core.coreagent_connection_missing in (_orig_missing, _pinned_missing)
        ):
            return dict.fromkeys(sorted(known_agent_cores()), KERNEL_READY)
        return _orig_map()

    monkeypatch.setattr(agent_core, "coreagent_connection_missing", _pinned_missing)
    monkeypatch.setattr(agent_core, "kernel_availability_map", _pinned_map)


@pytest.fixture(autouse=True)
def _redirect_protected_paths(tmp_path, monkeypatch):
    """把 frago 各模块里指向真人数据位置的 Path 常量改指到 tmp_path 镜像。

    扫 sys.modules 而非写死清单：pytest 收集用例时已 import 到被测模块，
    新增的同类常量下次自动进网，不需要有人记得来更新名单。
    """
    fake_home = tmp_path / "_fake_home"
    for module in list(sys.modules.values()):
        name = getattr(module, "__name__", "")
        if not name.startswith("frago"):
            continue
        try:
            members = list(vars(module).items())
        except Exception:
            continue
        for attr, value in members:
            if isinstance(value, Path) and _is_protected(value):
                monkeypatch.setattr(
                    module, attr, fake_home / value.relative_to(_REAL_HOME), raising=False
                )


@pytest.fixture(autouse=True)
def _redirect_codex_home(tmp_path, monkeypatch):
    """codex 家目录按 CODEX_HOME 现算（codex 自己也这么解析），用例一律指到临时目录。

    建好 ``sessions/``，照一台装了 codex 的机器的样子：有用例靠它判定「这场是 codex 的」，
    以前那份判定读的是真人的 ~/.codex/sessions。
    """
    codex_home = tmp_path / "_fake_home" / ".codex"
    (codex_home / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))


@pytest.fixture(autouse=True)
def _guard_protected_writes(request, monkeypatch):
    """拦住一切落到真人数据位置的写/删，当场报错而不是静默成功。"""

    def _explode(target, how: str):
        raise RuntimeError(
            f"测试 {request.node.nodeid} 试图 {how} 真人数据: {target}\n"
            f"这条路通向 20260725 那次事故（真人 config.json 被测试覆盖）。\n"
            f"改法：不要用 mock_home —— 它只打桩 Path.home()，"
            f"对 import 期就算死的模块级路径常量无效。\n"
            f"改用 monkeypatch.setattr(<模块>, '<常量名>', tmp_path / ...) "
            f"直接把那个常量指到临时目录。"
        )

    def wrap(orig, how, pick_target, is_write=None):
        """给一个写/删函数套上防护。

        pick_target 从本次调用的实参里取出「要动哪个路径」；
        is_write 为 None 表示这个函数天然就是写或删，无需再判模式。
        """

        def guarded(*args, **kwargs):
            if is_write is None or is_write(args, kwargs):
                target = pick_target(args, kwargs)
                if _is_protected(target):
                    _explode(target, how)
            return orig(*args, **kwargs)

        return guarded

    def first_arg(args, kwargs):
        """取第一个实参（Path 方法的 self、或 rmtree 的 path）。"""
        if args:
            return args[0]
        for key in ("path", "file"):
            if key in kwargs:
                return kwargs[key]
        return None

    def second_arg(keyword):
        """取第二个实参（改名类操作的目标端）。"""

        def pick(args, kwargs):
            return args[1] if len(args) > 1 else kwargs.get(keyword)

        return pick

    def open_target(args, kwargs):
        return kwargs.get("file", args[0] if args else None)

    def is_write_mode(args, kwargs):
        mode = kwargs.get("mode")
        if mode is None and len(args) > 1 and isinstance(args[1], str):
            mode = args[1]
        return any(c in (mode or "r") for c in "wax+")

    monkeypatch.setattr(Path, "write_text", wrap(Path.write_text, "写入", first_arg))
    monkeypatch.setattr(Path, "write_bytes", wrap(Path.write_bytes, "写入", first_arg))
    monkeypatch.setattr(Path, "open", wrap(Path.open, "打开写入", first_arg, is_write_mode))
    monkeypatch.setattr(Path, "unlink", wrap(Path.unlink, "删除", first_arg))
    monkeypatch.setattr(Path, "rename", wrap(Path.rename, "改名顶替", second_arg("target")))
    monkeypatch.setattr(
        builtins, "open", wrap(builtins.open, "打开写入", open_target, is_write_mode)
    )
    monkeypatch.setattr(os, "replace", wrap(os.replace, "改名顶替", second_arg("dst")))
    monkeypatch.setattr(shutil, "rmtree", wrap(shutil.rmtree, "递归删除", first_arg))
    monkeypatch.setattr(shutil, "copy2", wrap(shutil.copy2, "复制顶替", second_arg("dst")))
    monkeypatch.setattr(shutil, "copyfile", wrap(shutil.copyfile, "复制顶替", second_arg("dst")))


# ============================================================
# Fixture: Isolated Temp Directory Structure
# ============================================================


@pytest.fixture
def temp_frago_home(tmp_path: Path) -> Generator[Path]:
    """Create isolated ~/.frago directory structure.

    Creates:
        tmp_path/.frago/
            sessions/claude/
            recipes/atomic/, recipes/workflows/
            config.json
        tmp_path/.claude/
            projects/
            skills/
            commands/
    """
    frago_dir = tmp_path / ".frago"
    claude_dir = tmp_path / ".claude"

    # Create directory structure
    (frago_dir / "sessions" / "claude").mkdir(parents=True)
    (frago_dir / "recipes" / "atomic").mkdir(parents=True)
    (frago_dir / "recipes" / "workflows").mkdir(parents=True)
    (claude_dir / "projects").mkdir(parents=True)
    (claude_dir / "skills").mkdir(parents=True)
    (claude_dir / "commands").mkdir(parents=True)

    # Create empty config
    (frago_dir / "config.json").write_text("{}")

    yield tmp_path


@pytest.fixture
def mock_home(temp_frago_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Mock Path.home() to return isolated temp directory."""
    monkeypatch.setattr(Path, "home", lambda: temp_frago_home)
    # Also set FRAGO_SESSION_DIR for session storage
    monkeypatch.setenv(
        "FRAGO_SESSION_DIR", str(temp_frago_home / ".frago" / "sessions")
    )
    return temp_frago_home


# ============================================================
# Fixture: Singleton Cleanup
# ============================================================


@pytest.fixture(autouse=True)
def reset_singletons():
    """Reset all singleton instances between tests.

    This runs automatically after each test to ensure clean state.
    """
    yield

    # Reset RecipeRegistry singleton
    try:
        import frago.recipes.registry as recipe_reg

        recipe_reg._registry_instance = None
    except ImportError:
        pass

    # Reset SyncService singleton
    try:
        from frago.server.services.sync_service import SyncService

        SyncService._instance = None
    except ImportError:
        pass

    # Reset StateManager singleton
    try:
        from frago.server.state import StateManager

        StateManager.reset_instance()
    except ImportError:
        pass

    # Reset RecipeService cache
    try:
        from frago.server.services.recipe_service import RecipeService

        RecipeService._cache = None
    except ImportError:
        pass


# ============================================================
# Fixture: Subprocess Mocking
# ============================================================


@pytest.fixture
def mock_subprocess():
    """Mock subprocess.run and subprocess.Popen for all tests."""
    with patch("subprocess.run") as mock_run, patch("subprocess.Popen") as mock_popen:
        # Default successful response
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        yield {"run": mock_run, "popen": mock_popen}


@pytest.fixture
def mock_frago_subprocess():
    """Mock frago-specific subprocess calls via base.py."""
    with patch("frago.server.services.subprocess_utils.run_subprocess") as mock_run, patch(
        "frago.server.services.subprocess_utils.run_subprocess_background"
    ) as mock_bg:
        mock_run.return_value = MagicMock(returncode=0, stdout="{}", stderr="")

        yield {"run_subprocess": mock_run, "run_subprocess_background": mock_bg}


# ============================================================
# Fixture: Async Event Loop
# ============================================================


@pytest.fixture
def event_loop():
    """Create event loop for async tests."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


# ============================================================
# Fixture: Sample Test Data
# ============================================================


@pytest.fixture
def sample_session_data() -> dict:
    """Return sample session JSONL record data."""
    return {
        "type": "user",
        "sessionId": "test-session-123",
        "timestamp": "2025-01-15T10:00:00Z",
        "message": {"content": "Test message"},
    }


@pytest.fixture
def sample_recipe_metadata() -> dict:
    """Return sample recipe metadata.yaml content."""
    return {
        "name": "test_recipe",
        "description": "A test recipe",
        "type": "atomic",
        "runtime": "python",
        "tags": ["test"],
    }


@pytest.fixture
def sample_skill_frontmatter() -> str:
    """Return sample SKILL.md content."""
    return """---
name: test-skill
description: A test skill for unit testing
---

# Test Skill

This is a test skill.
"""
