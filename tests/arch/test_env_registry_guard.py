"""静态双模守卫：保证 frago.env_registry 是全仓环境变量唯一权威真源。

检查四道约束：
1. AST 字面量检查：src/frago/ 中所有 os.environ / os.getenv 静态键必须已在 ENV_REGISTRY 登记；
2. 前缀常量/动态键检查：src/frago/ 中所有匹配专属前缀的字符串字面量必须已登记（排除确认为非 env 常量的白名单）；
3. 反向死键检查：ENV_REGISTRY 中每一项必须仍在 src/frago/（不含自身）或 tests/（不含本守卫）被引用；
4. 禁新增手工黑名单检查：核心消费模块不得绕过 env_registry 私设并行剥离列表。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from frago.env_registry import (
    ENV_REGISTRY,
    child_agent_strip_env,
    daemon_strip_env,
    registered_names,
    session_identity_env,
    test_scrub_env as registry_test_scrub_env,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src" / "frago"
TESTS_DIR = REPO_ROOT / "tests"
REGISTRY_PATH = SRC_DIR / "env_registry.py"
SELF_PATH = Path(__file__).resolve()

_PREFIX_RE = re.compile(
    r"^(?:FRAGO_[A-Z0-9_]+|CLAUDE(?:_[A-Z0-9_]+|CODE)|ANTIGRAVITY_[A-Z0-9_]+|"
    r"CODEX_[A-Z0-9_]+|OPENCODE(?:_[A-Z0-9_]+)?|AGY_CLI_[A-Z0-9_]+|AI_AGENT)$"
)

# 确认为 Python 常量名 / __all__ 导出名 / 错误码，而非环境变量的字面量白名单。
_NON_ENV_LITERALS = frozenset(
    {
        "CLAUDE_PROJECTS_DIR",
        "CLAUDE_USAGE_KEYS",
        "CODEX_CACHE_FILE",
        "OPENCODE_CACHE_FILE",
        "FRAGO_WAKE_MARKERS",
        "FRAGO_CORE_MISSING",
    }
)


def _iter_src_py_files() -> list[Path]:
    return [
        p
        for p in sorted(SRC_DIR.rglob("*.py"))
        if "server/assets" not in p.as_posix() and p != REGISTRY_PATH
    ]


def _scan_src_env_keys() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """返回 (ast_env_keys, prefix_literal_keys)，均映射 key -> 相对路径集合。"""
    ast_keys: dict[str, set[str]] = {}
    prefix_keys: dict[str, set[str]] = {}

    for path in _iter_src_py_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(text, filename=rel)

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                val = node.value
                if _PREFIX_RE.match(val) and val not in _NON_ENV_LITERALS:
                    prefix_keys.setdefault(val, set()).add(rel)

            if isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Attribute) and fn.attr in ("get", "pop", "setdefault"):
                    target = fn.value
                    is_env = (isinstance(target, ast.Name) and target.id == "environ") or (
                        isinstance(target, ast.Attribute) and target.attr == "environ"
                    )
                    if (
                        is_env
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                    ):
                        key = node.args[0].value
                        if key and not key.startswith("_") and key.isascii() and key not in _NON_ENV_LITERALS:
                            ast_keys.setdefault(key, set()).add(rel)
                elif (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "getenv"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "os"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    key = node.args[0].value
                    if key not in _NON_ENV_LITERALS:
                        ast_keys.setdefault(key, set()).add(rel)

            if isinstance(node, ast.Subscript):
                target = node.value
                is_env = (isinstance(target, ast.Name) and target.id == "environ") or (
                    isinstance(target, ast.Attribute) and target.attr == "environ"
                )
                if (
                    is_env
                    and isinstance(node.slice, ast.Constant)
                    and isinstance(node.slice.value, str)
                ):
                    key = node.slice.value
                    if key not in _NON_ENV_LITERALS:
                        ast_keys.setdefault(key, set()).add(rel)

    return ast_keys, prefix_keys


def test_all_src_ast_env_keys_registered() -> None:
    """AST 扫描 src/frago/ 中全部 os.environ/os.getenv 静态键，未登记者必红。"""
    ast_keys, _ = _scan_src_env_keys()
    registered = set(registered_names())
    missing = {k: sorted(v) for k, v in sorted(ast_keys.items()) if k not in registered}
    assert not missing, (
        "发现未在 src/frago/env_registry.py 登记的静态环境变量读取点：\n"
        + "\n".join(f"  - {k}: {files}" for k, files in missing.items())
    )


def test_all_src_prefix_literals_registered() -> None:
    """扫描 src/frago/ 中全部专属前缀字符串字面量（含元组动态读键），未登记者必红。"""
    _, prefix_keys = _scan_src_env_keys()
    registered = set(registered_names())
    missing = {k: sorted(v) for k, v in sorted(prefix_keys.items()) if k not in registered}
    assert not missing, (
        "发现未在 src/frago/env_registry.py 登记的专属前缀环境变量字面量：\n"
        + "\n".join(f"  - {k}: {files}" for k, files in missing.items())
    )


def test_no_dead_keys_in_registry() -> None:
    """反向死键检查：注册表内每一项（排除少量外部二进制/CLI 契约剥离键）必须仍在 src/frago/ 或 tests/ 中实际出现。"""
    corpus_parts: list[str] = []
    for path in _iter_src_py_files():
        corpus_parts.append(path.read_text(encoding="utf-8", errors="ignore"))
    for path in sorted(TESTS_DIR.rglob("*.py")):
        if path.resolve() == SELF_PATH:
            continue
        corpus_parts.append(path.read_text(encoding="utf-8", errors="ignore"))
    corpus = "\n".join(corpus_parts)

    external = [name for name, spec in ENV_REGISTRY.items() if spec.external_contract]
    assert len(external) <= 5, f"external_contract 豁免过多（仅限外部 CLI/二进制契约防御剥离）：{external}"

    dead = [
        name
        for name, spec in ENV_REGISTRY.items()
        if not spec.external_contract and name not in corpus
    ]
    assert not dead, (
        "发现注册表中的死键（在 src/frago/ 与 tests/ 中均已无引用），请同步删除或核实：\n"
        + "\n".join(f"  - {k}" for k in dead)
    )


def test_core_consumers_derive_from_registry() -> None:
    """核心消费方必须从 env_registry 派生，禁止私设并行黑名单。"""
    from frago.agent_driver import kernel_backend, tmux_session
    from frago.server import launch_guard
    from frago.session import self_id

    assert self_id.SESSION_IDENTITY_ENV == session_identity_env()
    assert launch_guard.SESSION_IDENTITY_ENV is self_id.SESSION_IDENTITY_ENV
    assert launch_guard.DAEMON_STRIP_ENV == daemon_strip_env()
    assert set(launch_guard.KERNEL_RUNTIME_ENV).issubset(launch_guard.DAEMON_STRIP_ENV)
    assert "FRAGO_CLI_AGENT" in self_id.SESSION_IDENTITY_ENV
    assert "FRAGO_CLI_AGENT" in child_agent_strip_env()
    assert "FRAGO_CLI_AGENT" in registry_test_scrub_env()
    assert "CLAUDECODE" in self_id.SESSION_IDENTITY_ENV
    assert "CODEX_SANDBOX" in self_id.SESSION_IDENTITY_ENV
    assert "FRAGO_CLONE_DEPTH" in child_agent_strip_env()
    assert "FRAGO_KERNEL_API_KEY" in kernel_backend._KERNEL_CRED_ENVS
    assert "HTTP_PROXY" in tmux_session._PROXY_ENV_NAMES
    assert "FRAGO_ALLOW_CHECKOUT_CLI" not in registry_test_scrub_env()
    assert "PYTEST_CURRENT_TEST" not in registry_test_scrub_env()
    assert len(ENV_REGISTRY) >= 180


def test_no_manual_identity_blacklist_in_core_modules() -> None:
    """禁止在核心剥离模块内重新手写身份变量集合/元组。"""
    id_names = set(session_identity_env())
    checked_files = (
        SRC_DIR / "session" / "self_id.py",
        SRC_DIR / "server" / "launch_guard.py",
        SRC_DIR / "session" / "async_dispatch.py",
        SRC_DIR / "agent_driver" / "kernel_backend.py",
        SRC_DIR / "agent_driver" / "tmux_session.py",
    )
    offenders: list[str] = []
    for path in checked_files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            # 允许 _KERNEL_ENV_KEYS / env_by_agent 之类的内核映射，但禁止出现 5+ 身份键的扁平元组/集合/列表直接用于剥离
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                vals = [
                    elt.value
                    for elt in node.elts
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                ]
                hits = [v for v in vals if v in id_names]
                if len(hits) >= 5:
                    # 排除 self_id.ENV_KEYS（自身顺序声明）
                    if path.name == "self_id.py" and len(vals) == 6 and "CLAUDE_CODE_SESSION_ID" in vals:
                        continue
                    offenders.append(
                        f"{path.relative_to(REPO_ROOT)}:{node.lineno} 手工列出 {len(hits)} 项身份变量：{hits}"
                    )
    assert not offenders, "检测到核心模块内新增手工身份黑名单：\n" + "\n".join(offenders)
