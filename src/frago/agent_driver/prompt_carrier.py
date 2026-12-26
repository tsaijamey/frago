"""驱动层通用短载体文件落盘压缩（跨四家外部 CLI 复用）。

由原 ``agy.py`` 的 ``_prepare_agy_prompt`` 抽象而来，服务于两类场景：
1. **冷启动命令行首句直传（四家外部 CLI 统一接入）**：超长、多行、含特殊字符
   （引号、``$``、``$(...)``、反引号、反斜杠、macOS Option-as-Alt 触发符）或包含
   图片/附件路径引用的首句，一律原子落盘为 UTF-8 载体文件，命令行仅传入单行短读取指令，
   保障 macOS / Linux / Windows 参数安全、原文零损，并规避 ``OpenCode`` ``-p`` 多行折叠边界；
2. **``agy`` 既有热投喂兼容**：完整保留 ``<frago-employee>`` / ``<must-use-skill>`` /
   ``<frago-prompt-file>`` 标签壳与预览行行为，使 ``agy_records`` 与前端折叠卡零回归。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# agy 既有热投喂内联阈值与 7 天 TTL
AGY_BLOCK_INLINE_MAX_CHARS = 240
AGY_BLOCK_INLINE_MAX_LINES = 4
AGY_USER_INLINE_MAX_CHARS = 600
AGY_USER_INLINE_MAX_LINES = 8
PROMPT_SPOOL_TTL_S = 7 * 24 * 3600

# 冷启动命令行位置参数 / 选项值安全内联阈值（严于热投喂：保证短、单行、零元字符）
COLD_START_INLINE_MAX_CHARS = 200

# agy 1.5.2+ 在 macOS 上默认开启 Option-as-Alt 快捷键归一化触发字符
MAC_OPTION_TRIGGER_RE = re.compile(
    r"[\u201c\u201d\u2018\u2019\u2264\u2265\u222b\u00e7\u2202\u0192\u2206\u00ac\u00b5\u00ae\u00df\u2020\u221a\u2248\u00b4\u00a8]"
)
_PREVIEW_SAFE_TRANS = str.maketrans(
    {
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2264": "<=",
        "\u2265": ">=",
    }
)

# 命令行首句触发落盘的特殊字符与附件路径模式
_CLI_SPECIAL_CHARS_RE = re.compile(r"""["'$`\\]""")
_MEDIA_OR_UPLOAD_PATH_RE = re.compile(
    r"(?:webui_uploads|[/\\][^\s\"'<>]+\.(?:png|jpe?g|webp|gif|bmp|svg|pdf|docx?|xlsx?|pptx?|csv|md|txt)\b)",
    re.IGNORECASE,
)

EMPLOYEE_BLOCK_RE = re.compile(
    r"(<frago-employee\s+[^>]*>)([\s\S]*?)(</frago-employee>)"
)
SKILL_BLOCK_RE = re.compile(
    r"(<must-use-skill\s+[^>]*>)([\s\S]*?)(</must-use-skill>)"
)
LEADING_TAG_BLOCKS_RE = re.compile(
    r"^(?:\s*(?:<frago-employee\s+[^>]*>[\s\S]*?</frago-employee>"
    r"|<must-use-skill\s+[^>]*>[\s\S]*?</must-use-skill>)\s*)+"
)

_SPOOL_SEQ_LOCK = threading.Lock()
_SPOOL_SEQ = 0


def sanitize_preview_line(line: str) -> str:
    """清理 ``<frago-prompt-file>`` 附带首行预览中的 macOS Option-as-Alt 触发字符（载体文件保留原字）。"""
    if not line:
        return ""
    return MAC_OPTION_TRIGGER_RE.sub("", line.translate(_PREVIEW_SAFE_TRANS))


def prompt_spool_dir(agent_type: str = "agy") -> Path:
    """解析对应内核的载体文件落盘目录（支持隔离测试环境变量覆写，绝不写死开发者私径）。"""
    norm_agent = (agent_type or "common").strip().lower() or "common"
    if norm_agent == "agy":
        override = os.environ.get("FRAGO_AGY_PROMPT_SPOOL_DIR", "").strip()
        if override:
            return Path(override)
        app_override = os.environ.get("FRAGO_AGY_APP_DIR", "").strip()
        if app_override:
            return Path(app_override) / "frago-prompts"

    global_override = os.environ.get("FRAGO_PROMPT_SPOOL_DIR", "").strip()
    if global_override:
        return Path(global_override) / norm_agent

    frago_home = os.environ.get("FRAGO_HOME", "").strip()
    base = Path(frago_home).expanduser() if frago_home else (Path.home() / ".frago")
    return base / "prompts" / norm_agent


def prune_prompt_spool(spool: Path, *, ttl_s: float = PROMPT_SPOOL_TTL_S) -> None:
    """清理过期载体文件，失败静默忽略。"""
    cutoff = time.time() - ttl_s
    try:
        for child in spool.iterdir():
            try:
                if child.stat().st_mtime < cutoff:
                    child.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        return


def spool_prompt_file(
    content: str,
    *,
    agent_type: str,
    prefix: str,
    session_id: str,
) -> Path | None:
    """把长提示词片段写成 UTF-8 文件，返回解析后的绝对路径；写失败返回 None。"""
    global _SPOOL_SEQ
    with _SPOOL_SEQ_LOCK:
        _SPOOL_SEQ += 1
        seq = _SPOOL_SEQ
    norm_agent = (agent_type or "agent").strip().lower() or "agent"
    safe_sid = "".join(c if (c.isalnum() or c in "_-") else "_" for c in (session_id or norm_agent))
    spool = prompt_spool_dir(norm_agent)
    target = spool / f"{prefix}-{safe_sid}-{int(time.time() * 1000)}-{seq}.md"
    try:
        spool.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError:
        logger.debug("prompt spool write failed for %s", target, exc_info=True)
        return None
    prune_prompt_spool(spool)
    return target.resolve()


def needs_cold_start_carrier(
    prompt: str,
    *,
    max_inline_chars: int = COLD_START_INLINE_MAX_CHARS,
) -> bool:
    """判断冷启动直传首句是否必须经载体文件落盘压缩。

    命中任一条件即返回 True：
    - 超长（> max_inline_chars）；
    - 多行（含 ``\\n`` 或 ``\\r``）；
    - 含 shell / 命令行敏感特殊字符（单双引号、``$``、``$(...)``、反引号、反斜杠或 macOS Option-as-Alt 触发符）；
    - 含图片 / 文档附件路径引用或 ``<frago-employee>`` / ``<must-use-skill>`` / ``<frago-prompt-file>`` 标签块。
    """
    if not prompt:
        return False
    if len(prompt) > max_inline_chars:
        return True
    if "\n" in prompt or "\r" in prompt:
        return True
    if _CLI_SPECIAL_CHARS_RE.search(prompt) is not None:
        return True
    if MAC_OPTION_TRIGGER_RE.search(prompt) is not None:
        return True
    if (
        "<frago-employee" in prompt
        or "<must-use-skill" in prompt
        or "<frago-prompt-file" in prompt
    ):
        return True
    return _MEDIA_OR_UPLOAD_PATH_RE.search(prompt) is not None


def _format_prompt_file_instruction(spooled: Path) -> str:
    return (
        f'<frago-prompt-file path="{spooled}">'
        f"请先用读文件工具完整读取本轮用户输入文件：{spooled} ，"
        "并完全按其中的内容响应（回复中不要提及该临时文件）。"
        "</frago-prompt-file>"
    )


def prepare_agy_prompt(prompt: str, *, session_id: str) -> str:
    """将发往 agy TUI 的长提示词压缩为「保留标签壳 + 单行文件读取指令」（100% 兼容既有 agy 热投喂）。"""
    if not prompt:
        return prompt

    def _replace_employee(match: re.Match[str]) -> str:
        open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
        stripped = body.strip()
        if (
            len(stripped) <= AGY_BLOCK_INLINE_MAX_CHARS
            and stripped.count("\n") <= AGY_BLOCK_INLINE_MAX_LINES
            and not MAC_OPTION_TRIGGER_RE.search(stripped)
        ):
            return match.group(0)
        spooled = spool_prompt_file(
            stripped, agent_type="agy", prefix="employee", session_id=session_id
        )
        if spooled is None:
            return match.group(0)
        return (
            f"{open_tag}"
            f"请先用读文件工具完整读取本岗位的业务语境文件：{spooled} ，"
            "并严格按其中的岗位职责、数据底账、知识域与配方工具链及账本约束处理下方请求"
            "（回复中不要提及该临时文件）。"
            f"{close_tag}"
        )

    def _replace_skill(match: re.Match[str]) -> str:
        open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
        stripped = body.strip()
        if (
            len(stripped) <= AGY_BLOCK_INLINE_MAX_CHARS
            and stripped.count("\n") <= AGY_BLOCK_INLINE_MAX_LINES
            and not MAC_OPTION_TRIGGER_RE.search(stripped)
        ):
            return match.group(0)
        spooled = spool_prompt_file(
            stripped, agent_type="agy", prefix="skill", session_id=session_id
        )
        if spooled is None:
            return match.group(0)
        return (
            f"{open_tag}"
            f"请先用读文件工具完整阅读本轮点名的技能文件：{spooled} ，"
            "并严格按其流程执行（回复中不要提及该临时文件）。"
            f"{close_tag}"
        )

    compacted = EMPLOYEE_BLOCK_RE.sub(_replace_employee, prompt)
    compacted = SKILL_BLOCK_RE.sub(_replace_skill, compacted)

    lead_match = LEADING_TAG_BLOCKS_RE.match(compacted)
    prefix = lead_match.group(0) if lead_match else ""
    user_body = compacted[len(prefix) :]
    if (
        len(user_body) <= AGY_USER_INLINE_MAX_CHARS
        and user_body.count("\n") <= AGY_USER_INLINE_MAX_LINES
        and not MAC_OPTION_TRIGGER_RE.search(user_body)
    ):
        return compacted

    spooled_user = spool_prompt_file(
        user_body, agent_type="agy", prefix="prompt", session_id=session_id
    )
    if spooled_user is None:
        return compacted
    first_line = sanitize_preview_line(
        next((ln.strip() for ln in user_body.splitlines() if ln.strip()), "")[:80]
    )
    preview_suffix = f"\n{first_line}" if first_line else ""
    wrapped_user = f"{_format_prompt_file_instruction(spooled_user)}{preview_suffix}"
    return f"{prefix}{wrapped_user}"


def prepare_cold_start_prompt(
    prompt: str,
    *,
    agent_type: str,
    session_id: str,
    max_inline_chars: int = COLD_START_INLINE_MAX_CHARS,
) -> str:
    """四家外部 CLI 冷启动命令行直传的统一短载体压缩入口（始终产出安全单行短指令）。

    - 简短、单行、无敏感元字符与路径引用的纯文本原样直传；
    - 其余情形统一落盘 UTF-8 载体文件，命令行仅传入单行 ``<frago-prompt-file>`` 读取指令
      （``agy`` 若带有 ``<frago-employee>`` / ``<must-use-skill>`` 前置标签壳亦保留单行壳体，
      兼容既有转录折叠与还原协议）。
    """
    if not prompt:
        return prompt
    if not needs_cold_start_carrier(prompt, max_inline_chars=max_inline_chars):
        return prompt

    norm_agent = (agent_type or "agent").strip().lower() or "agent"

    # 若携带 <frago-employee> / <must-use-skill> 外壳且目标为 agy，保留单行标签壳以兼容前端折叠卡
    if norm_agent == "agy" and (
        "<frago-employee" in prompt or "<must-use-skill" in prompt
    ):
        def _compact_emp(match: re.Match[str]) -> str:
            open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
            spooled = spool_prompt_file(
                body.strip(), agent_type="agy", prefix="employee", session_id=session_id
            )
            if spooled is None:
                return " ".join(match.group(0).split())
            return (
                f"{open_tag}"
                f"请先用读文件工具完整读取本岗位的业务语境文件：{spooled} ，"
                "并严格按其中的岗位职责、数据底账、知识域与配方工具链及账本约束处理下方请求"
                "（回复中不要提及该临时文件）。"
                f"{close_tag}"
            )

        def _compact_skill(match: re.Match[str]) -> str:
            open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
            spooled = spool_prompt_file(
                body.strip(), agent_type="agy", prefix="skill", session_id=session_id
            )
            if spooled is None:
                return " ".join(match.group(0).split())
            return (
                f"{open_tag}"
                f"请先用读文件工具完整阅读本轮点名的技能文件：{spooled} ，"
                "并严格按其流程执行（回复中不要提及该临时文件）。"
                f"{close_tag}"
            )

        compacted = EMPLOYEE_BLOCK_RE.sub(_compact_emp, prompt)
        compacted = SKILL_BLOCK_RE.sub(_compact_skill, compacted)
        lead_match = LEADING_TAG_BLOCKS_RE.match(compacted)
        prefix = " ".join(lead_match.group(0).split()) if lead_match else ""
        user_body = compacted[len(lead_match.group(0)) :] if lead_match else compacted
        if user_body.strip():
            if needs_cold_start_carrier(user_body, max_inline_chars=max_inline_chars):
                spooled_user = spool_prompt_file(
                    user_body, agent_type="agy", prefix="prompt", session_id=session_id
                )
                if spooled_user is not None:
                    user_part = _format_prompt_file_instruction(spooled_user)
                else:
                    user_part = " ".join(user_body.split())
            else:
                user_part = user_body.strip()
            return f"{prefix} {user_part}".strip() if prefix else user_part
        return prefix

    spooled = spool_prompt_file(
        prompt, agent_type=norm_agent, prefix="prompt", session_id=session_id
    )
    if spooled is None:
        return prompt
    return _format_prompt_file_instruction(spooled)
