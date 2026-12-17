"""员工会话被换成别家内核时，留一条事后查得到的记录。

岗位配置（``~/.frago/employees/<id>.json`` 的 ``agent_kernel``）说的是「这个岗位平时
用哪一家」。人在界面上起会话时是可以临时换掉它的——难活确实值得用更强的模型。允许换，
但换这件事必须留痕：否则事后翻会话清单，只看得见「这场会话属于 hr」，看不出它当时跑
的是 claude 而 hr 配的是 agy；账单按另一家计价，两件事对不上时没有任何东西可以拿来对账。

记录落在一份只追加的 JSONL 里，与对话元数据、会话本体库放在同一个 ``~/.frago/workbench``
目录下（``kernel-overrides.jsonl``）。一条一行，人在终端里 ``cat`` / ``jq`` 就能查：

    jq -c 'select(.employee=="hr")' ~/.frago/workbench/kernel-overrides.jsonl

**为什么不发通知**：换内核是人在界面上刚刚做过的动作，他自己知道。把这件事再推成一条
会响的消息，等于每天为一件已经知道的事付一次注意力。记录是给「事后对账」用的，不是给
「当下提醒」用的。

写失败一律吞掉：记不上账最多让一次事后核对少一行，起会话本身不该因此起不来。
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: 记录的默认落点。测试与配方可以显式传 ``path`` 换一处，不住在真人家目录里。
DEFAULT_OVERRIDES_PATH = Path.home() / ".frago" / "workbench" / "kernel-overrides.jsonl"


def overrides_path() -> Path:
    """当前该写到哪份文件。跟 ``FRAGO_HOME`` 走，便于临时环境与测试隔离。"""
    home = os.environ.get("FRAGO_HOME")
    if home:
        return Path(home) / "workbench" / "kernel-overrides.jsonl"
    return DEFAULT_OVERRIDES_PATH


def record_kernel_override(
    *,
    employee_id: str,
    configured_kernel: str,
    actual_kernel: str,
    session_id: str | None = None,
    handle: str | None = None,
    cwd: str = "",
    source: str = "webui",
    path: Path | None = None,
) -> dict[str, Any] | None:
    """记一条「这一场与岗位配置不一样」，返回落盘的那一行；写不动时返回 None。

    编号可能还没到（codex / opencode / agy 要等认领），所以 ``session_id`` 允许为空，
    此时 ``handle`` 是这一场当时唯一的身份，一并写进去——等编号认到了，拿 handle 还能
    在 :mod:`~frago.server.services.workbench_new_session` 那边对上。
    """
    entry: dict[str, Any] = {
        "at": int(time.time()),
        "at_text": time.strftime("%Y-%m-%d %H:%M:%S"),
        "employee": str(employee_id or "").strip(),
        "configured_kernel": str(configured_kernel or "").strip(),
        "actual_kernel": str(actual_kernel or "").strip(),
        "session_id": (session_id or None),
        "handle": (handle or None),
        "cwd": str(cwd or ""),
        "source": source,
    }
    target = Path(path) if path is not None else overrides_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("内核覆盖记录没写进去（%s）", target, exc_info=True)
        return None
    return entry


def read_kernel_overrides(
    *,
    limit: int = 0,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    """读回记录（按写入顺序，``limit`` > 0 时只取最近 N 条）。

    单行解析不了就跳过那一行：一份只追加的账里混进半行（写到一半断电）不该让整份读不出来。
    """
    target = Path(path) if path is not None else overrides_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
    if limit > 0:
        return entries[-limit:]
    return entries
