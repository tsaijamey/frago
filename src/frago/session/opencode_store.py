"""opencode 会话库的只读访问层 + frago 侧身份映射。

opencode 把会话搬进了 SQLite（``~/.local/share/opencode/opencode.db``），
结构比 claude 的 JSONL 还整齐：一个用户轮次产生多条助手消息，中途每段工具
调用都带 ``finish=="tool-calls"``，末段带别的取值（``stop`` 居多，也有
``unknown`` 与干脆没有这个字段的），而同一轮的全部助手消息共享同一个指向那条
用户消息的 ``parentID``；每段写完那一刻都会补上 ``time.completed``。轮次边界与
完成时刻因此都是结构化可判的，NEVER 需要从屏幕上刮。

**这个库有两套表，本模块两套都认**（2026-10-09 补）：

- 1.18 及以前：会话在 ``session``，消息在 ``message``（``parentID`` 圈定轮次），
  片段在独立的 ``part`` 表，靠 ``part.message_id`` 挂回消息。
- 2.0 起：会话在 ``session_v2``，消息在 ``session_message``（``seq`` 定序，
  轮次边界改为「最后一条 user 之后的那批 assistant」），**片段不再单独成表**，
  而是嵌在消息 ``data.content`` 数组里；工具片段的字段也跟着改了名
  （``tool``→``name``、``state.output``→``state.content``）。

判断用哪一套只看**这场会话住在哪张表**，不看 opencode 版本号：升级当天库里两套
并存，旧会话仍在旧表里，混着读才是对的。缺哪张表就当哪套不存在。

两套表都读不出来时一律返回 None / 空——不许因为新版本多了一张表就让旧机器报错。

放在 ``session/`` 是分层要求（spec 20260725 Phase 1）：驱动层与会话子系统都
要读这个库，而 ``session/`` 禁止依赖 ``agent_driver/``，所以只能落在下层由
``agent_driver`` 正向依赖。

硬约束：
- 打开数据库 MUST 只读（``mode=ro``），NEVER 执行任何写语句。opencode 正在跑
  时持有该库，读失败当次返回 None / 空即可，NEVER 重试风暴。
- 库不存在 / 会话不存在 / 内容损坏一律返回 None，NEVER 向调用方抛。
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.compat import strip_windows_drive_leading_slash
from frago.session.engine_cli import run_engine_command

try:  # pragma: no cover - Windows 上没有这个模块
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# opencode 的会话库默认位置。测试经 ``FRAGO_OPENCODE_DB`` 指向临时库。
DEFAULT_DB_PATH = Path.home() / ".local/share/opencode/opencode.db"

# frago 侧的身份映射文件：frago 会话标识 → opencode 原生会话 id。
# 设备本地运行时产物（对端机器上的 opencode 会话 id 无意义），已列进
# ``frago-home-gitignore.template``，不跨设备同步。
BINDINGS_PATH = Path.home() / ".frago" / "opencode-sessions.json"

# 映射文件上那一段"读 → 改 → 写"的互斥。两层都要，缺一不可：
#
# - ``_BINDINGS_LOCK``（进程内）管线程。``flock`` 挂在**打开文件描述**上，本进程里
#   两个线程各自 open 一次锁文件就各持一把锁、谁也不等谁，光靠它挡不住本机的多线程
#   场景（同一条注释在 ``server/identity.py`` 已经写过一次）。
# - ``flock``（跨进程）管多个 frago 进程。用 ``threading`` 锁挡不住另一个进程。
#
# 锁文件是**旁挂**的一个文件，不是映射文件本身：落盘走"临时文件 + ``os.replace``"，
# 替换会把 inode 换掉，等在旧 inode 上的那个进程醒来时手里那把锁已经指不着映射文件
# 了，会读到旧内容再覆盖赢家写进去的那份。
_BINDINGS_LOCK = threading.Lock()

# 唯一表示"后面还有下一段"的结束标记。一条助手消息带 ``time.completed`` 就说明这
# 一段已经写完了，而这一段是不是**本轮的最后一段**，只看它是不是工具调用段。
#
# 判据 MUST 是黑名单而不是白名单。真实会话库里助手消息的结束标记分布：``stop`` 61
# 条、``tool-calls`` 172 条、无该字段 6 条、``unknown`` 1 条——后两类同样全部带完成
# 时刻，即同样已经结束。按白名单只认 ``stop`` 时它们被判成"没答完"，本轮一路空等到
# 超时（现场：一轮跑满 300 秒，而库里那条消息早就写完了）。结束标记随 provider 与
# 模型变，白名单永远追不完；``tool-calls`` 才是那个含义明确、必须排除的取值。
FINISH_CONTINUES = "tool-calls"

# 归档同步侧仍在用的"正常收尾"取值。NEVER 拿它当轮次完成判据（见上）。
FINISH_DONE = "stop"

# 助手消息下要保留的片段类型。``reasoning``（思考）与工具类片段一律丢弃。
_TEXT_PART_TYPE = "text"


@dataclass(frozen=True)
class OpencodeTurn:
    """从 opencode 会话库读出的一轮结果。"""

    parent_id: str
    """本轮那条 user 消息的 id；同轮助手消息全部指向它。"""

    final_message_id: str | None
    """本轮终结那条助手消息的 id；本轮未答完时为 None。"""

    done: bool
    """本轮存在"带完成时刻且不是工具调用段"的助手消息时为真。"""

    text: str
    """本轮全部助手消息的 text 片段按时间升序聚合。"""

    completed_at: int | None
    """终结那条消息的 ``time.completed``（毫秒）；未答完时为 None。"""

    error: str | None = None
    """本轮终结消息附带的报错说明（如 APIError）；无报错时为 None。"""

    tool_decision_cards: tuple[dict[str, Any], ...] = ()
    """本轮助手消息工具片段中通过 ``frago (app )?ask`` 产出的结构化决策卡。"""


def _extract_message_error(data: dict[str, Any]) -> str | None:
    """从 opencode assistant 消息信封提取报错摘要（若有）。"""
    raw = data.get("error")
    if not raw:
        return None
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, dict):
        name = str(raw.get("name") or "").strip()
        err_data = raw.get("data")
        data_dict = err_data if isinstance(err_data, dict) else {}
        status_code = data_dict.get("statusCode")
        if status_code is None:
            status_code = raw.get("statusCode")
        msg = data_dict.get("message")
        if not isinstance(msg, str) or not msg.strip():
            msg = raw.get("message")
        msg_str = msg.strip() if isinstance(msg, str) else ""
        head = f"{name}:{status_code}" if (name and status_code is not None) else name
        if head and msg_str:
            return f"{head}: {msg_str}"
        if msg_str:
            return msg_str
        if head:
            return head
        try:
            return json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(raw).strip() or None
    return str(raw).strip() or None


def db_path() -> Path:
    """会话库路径。``FRAGO_OPENCODE_DB`` 覆盖（单测据此指向临时库）。"""
    override = os.environ.get("FRAGO_OPENCODE_DB")
    return Path(override) if override else DEFAULT_DB_PATH


def _connect() -> sqlite3.Connection | None:
    """只读打开会话库。库不存在 / 打不开返回 None，NEVER 抛。"""
    path = db_path()
    if not path.exists():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        logger.debug("opencode db open failed: %s", exc)
        return None


def _loads(raw: Any) -> dict[str, Any]:
    """把 ``data`` 列的 JSON 文本解析成字典；损坏时当空字典。"""
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ── 两套表的探测与 v2 读取原语 ──────────────────────────────────────
# 1.18 的表名 / 2.0 的表名。两套并存于升级当天的库里，故按"这场会话住在哪张表"
# 分流，而不是按版本号一刀切。
_LEGACY_SESSION_TABLE = "session"
_LEGACY_MESSAGE_TABLE = "message"
_LEGACY_PART_TABLE = "part"
_V2_SESSION_TABLE = "session_v2"
_V2_MESSAGE_TABLE = "session_message"
_V2_PART_TABLE = "session_part"

# 会话分流结果。``None`` 表示两张表里都没有这场会话。
KIND_V2 = "v2"
KIND_LEGACY = "legacy"


def _table_names(conn: sqlite3.Connection) -> frozenset[str] | None:
    """库里现存的表名；读不动（打不开 / 文件损坏）时返回 None。

    返回 ``None`` 与返回空集合是两回事，调用方 MUST 分开处理：空集合是"读到了，
    这个库里一张表都没有"，``None`` 是"根本没读成"。存在性问句在后者上必须保守
    答"在"——一次读失败不等于会话被删了，混成同一个值就会把好绑定清掉。
    """
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    except sqlite3.Error as exc:
        logger.debug("opencode table listing failed: %s", exc)
        return None
    return frozenset(str(row[0]) for row in rows if row and row[0])


def _session_kind(conn: sqlite3.Connection, session_id: str) -> str | None:
    """这场会话住在哪套表里；两套都没有返回 None。

    先问 v2：新会话一律进 v2，先问它能把常见情形压到一次查询。库读不动时同样
    返回 None，由调用方按各自的语义兜底（存在性问句保守答"在"，内容问句答"没有"）。
    """
    names = _table_names(conn)
    if names is None:
        return None
    for table, kind in (
        (_V2_SESSION_TABLE, KIND_V2),
        (_LEGACY_SESSION_TABLE, KIND_LEGACY),
    ):
        if table not in names:
            continue
        try:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE id = ? LIMIT 1",  # noqa: S608 - 表名是常量
                (session_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            logger.debug("opencode session kind probe failed: %s", exc)
            return None
        if row:
            return kind
    return None


def _v2_rows(conn: sqlite3.Connection, session_id: str) -> list[tuple[str, str, dict]]:
    """该会话的 v2 消息，按 ``seq`` 升序：``(message_id, type, data)``。

    ``type`` 取 ``user`` / ``assistant`` / ``idle`` / ``synthetic`` / ``system``。
    2.0 的消息不带 ``parentID``，轮次边界由次序决定（见 :func:`_v2_latest_turn`）。
    """
    rows = conn.execute(
        "SELECT id, type, data FROM session_message WHERE session_id = ? "
        "ORDER BY seq ASC, time_created ASC, id ASC",
        (session_id,),
    ).fetchall()
    return [(str(mid), str(mtype or ""), _loads(raw)) for mid, mtype, raw in rows]


def _v2_is_synthetic(mtype: str, data: dict[str, Any]) -> bool:
    """这条消息是不是 opencode 自己注入的编辑器上下文（不是人打的字）。

    1.18 把这件事标在片段上（``part.synthetic``），2.0 提到消息层（``type``）。
    两处都要认，否则注入回显会被当成真人提问混进归档。
    """
    return mtype == "synthetic" or bool(data.get("synthetic"))


def _v2_content(data: dict[str, Any]) -> list[dict[str, Any]]:
    """消息里嵌的片段数组。空 / 形状不对当空数组。"""
    content = data.get("content")
    if not isinstance(content, list):
        return []
    return [part for part in content if isinstance(part, dict)]


_V2_TOOL_TEXT_JOIN = "\n"


def _v2_normalize_part(part: dict[str, Any], mtype: str) -> dict[str, Any]:
    """把 v2 的片段字段名翻成 1.18 的那一套，下游规则因此只需一份。

    两处改名：工具名在 v2 叫 ``name``（1.18 叫 ``tool``）；工具产出在 v2 是
    ``state.content`` 的富文本数组（1.18 是 ``state.output`` 的字符串）。外加
    ``synthetic`` 的落点从片段搬到消息类型上，这里补回去——``part_payloads``
    只认片段上那个字段。
    """
    out = dict(part)
    if mtype == "synthetic":
        out["synthetic"] = True
    if out.get("type") == "tool":
        if "tool" not in out and isinstance(out.get("name"), str):
            out["tool"] = out["name"]
        if "callID" not in out and isinstance(out.get("id"), str):
            out["callID"] = out["id"]
        state = out.get("state")
        if isinstance(state, dict) and "output" not in state:
            state = dict(state)
            content = state.get("content")
            if isinstance(content, list):
                state["output"] = _V2_TOOL_TEXT_JOIN.join(
                    str(entry.get("text", ""))
                    for entry in content
                    if isinstance(entry, dict) and entry.get("type") == "text"
                )
            out["state"] = state
    return out


def _v2_user_text_part(mtype: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    """用户消息的正文片段：2.0 把它挂在消息的 ``text`` 上，不在 ``content`` 里。

    只有 ``user`` 才有这一层；``system`` / ``idle`` 之类没有正文，返回空。注入的
    编辑器上下文同样从这里来，故 ``synthetic`` 要标上——下游据此整条丢弃。
    """
    if mtype != "user":
        return []
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        return []
    part: dict[str, Any] = {"type": _TEXT_PART_TYPE, "text": text}
    if _v2_is_synthetic(mtype, data):
        part["synthetic"] = True
    return [part]


def _v2_session_parts_by_message(
    conn: sqlite3.Connection,
    message_ids: list[str],
    *,
    names: frozenset[str] | None = None,
) -> dict[str, list[tuple[int, int, int, dict[str, Any]]]]:
    """读取 opencode 2.6+ 独立 ``session_part`` 表片段，按 ``message_id`` 分组并按 ``ordinal`` 升序排列。

    每条返回 ``(ordinal, time_created, time_updated, parsed_data_dict)``。
    若数据库无 ``session_part`` 表（2.0–2.5）或 ``message_ids`` 为空，直接返回空字典。
    """
    if not message_ids:
        return {}
    table_names = names if names is not None else (_table_names(conn) or frozenset())
    if _V2_PART_TABLE not in table_names:
        return {}
    out: dict[str, list[tuple[int, int, int, dict[str, Any]]]] = {}
    for start in range(0, len(message_ids), 500):
        chunk = message_ids[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        try:
            rows = conn.execute(
                f"SELECT message_id, ordinal, time_created, time_updated, data "  # noqa: S608
                f"FROM {_V2_PART_TABLE} WHERE message_id IN ({placeholders}) "
                "ORDER BY ordinal ASC, time_created ASC",
                tuple(chunk),
            ).fetchall()
        except sqlite3.Error as exc:
            logger.debug("opencode session_part read failed: %s", exc)
            return out
        for mid, ordinal, created, updated, raw in rows:
            part = _loads(raw)
            if not part:
                continue
            ord_int = ordinal if isinstance(ordinal, int) else 0
            created_int = created if isinstance(created, int) else 0
            updated_int = updated if isinstance(updated, int) else created_int
            out.setdefault(str(mid), []).append((ord_int, created_int, updated_int, part))
    return out


def _v2_part_items(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    order: str = "seq",
    since_updated: int | None = None,
) -> tuple[list[dict[str, Any]], PartCursor | None]:
    """把 v2 的消息内嵌片段（2.0–2.5）或独立 ``session_part`` 片段（2.6+）摊成与 1.18 同形状的条目。"""
    names = _table_names(conn) or frozenset()
    has_v2_part = _V2_PART_TABLE in names
    sort = (
        "time_created ASC, seq ASC, id ASC"
        if order == "created"
        else "time_updated ASC, seq ASC, id ASC"
    )
    if since_updated is not None and has_v2_part:
        sql = (
            "SELECT id, type, time_created, time_updated, data FROM session_message "
            "WHERE session_id = ? AND ("
            "time_updated >= ? OR id IN ("
            f"SELECT DISTINCT message_id FROM {_V2_PART_TABLE} "  # noqa: S608
            "WHERE session_id = ? AND time_updated >= ?"
            ")) "
            f"ORDER BY {sort}"
        )
        params: list[Any] = [session_id, since_updated, session_id, since_updated]
    else:
        sql = (
            "SELECT id, type, time_created, time_updated, data FROM session_message "
            "WHERE session_id = ? "
        )
        params = [session_id]
        if since_updated is not None:
            sql += "AND time_updated >= ? "
            params.append(since_updated)
        sql += f"ORDER BY {sort}"

    msg_rows = conn.execute(sql, tuple(params)).fetchall()
    parts_by_msg: dict[str, list[tuple[int, int, int, dict[str, Any]]]] = {}
    if has_v2_part and msg_rows:
        mids = [str(row[0]) for row in msg_rows]
        parts_by_msg = _v2_session_parts_by_message(conn, mids, names=names)

    items: list[dict[str, Any]] = []
    trailing: PartCursor | None = None

    def _advance_trailing(ts: int, pid: str) -> None:
        nonlocal trailing
        if trailing is None or ts > trailing.time_updated or (
            ts == trailing.time_updated and pid > trailing.part_id
        ):
            trailing = PartCursor(time_updated=ts, part_id=pid)

    for mid, mtype, created, updated, raw in msg_rows:
        mid_str = str(mid)
        data = _loads(raw)
        created_int = created if isinstance(created, int) else 0
        updated_int = updated if isinstance(updated, int) else created_int
        _advance_trailing(updated_int, mid_str)
        role = "user" if mtype == "user" else "assistant"
        content = _v2_content(data)
        if content:
            for index, part in enumerate(content):
                part_stamp = part.get("time")
                if isinstance(part_stamp, dict) and isinstance(part_stamp.get("created"), int):
                    created_int_part = part_stamp["created"]
                else:
                    created_int_part = created_int
                items.append(
                    {
                        "part": _v2_normalize_part(part, str(mtype or "")),
                        "role": role,
                        "message_id": mid_str,
                        "time_created": created_int_part,
                        "time_updated": updated_int,
                        "part_id": f"{mid_str}:{index:04d}",
                    }
                )
            continue

        # 2.6+ 助手片段拆出到独立 session_part 表，session_message.data.content 为空数组
        ext_parts = parts_by_msg.get(mid_str)
        if ext_parts:
            for ord_int, part_created, part_updated, part in ext_parts:
                pid_str = f"{mid_str}:{ord_int:04d}"
                _advance_trailing(part_updated, pid_str)
                items.append(
                    {
                        "part": _v2_normalize_part(part, str(mtype or "")),
                        "role": role,
                        "message_id": mid_str,
                        "time_created": part_created or created_int,
                        "time_updated": part_updated or updated_int,
                        "part_id": pid_str,
                    }
                )
            continue

        # 2.0+ 的用户消息正文挂在 session_message.data.text 上
        for index, part in enumerate(_v2_user_text_part(mtype, data)):
            items.append(
                {
                    "part": _v2_normalize_part(part, str(mtype or "")),
                    "role": role,
                    "message_id": mid_str,
                    "time_created": created_int,
                    "time_updated": updated_int,
                    "part_id": f"{mid_str}:{index:04d}",
                }
            )
    return items, trailing


# ── 会话认领 ────────────────────────────────────────────────────────
def normalize_directory(directory: str) -> str:
    """把工作目录归一化到解析过软链接的真实路径。

    opencode 存进 ``session.directory`` 的是真实路径：macOS 上 ``/tmp`` 是指向
    ``/private/tmp`` 的软链接，tmux 会话以 ``-c /tmp/x`` 起来时 ``session.cwd``
    还是 ``/tmp/x``，而库里记的是 ``/private/tmp/x``。不归一化就精确匹配，认领
    永远落空，而且是静默落空——没有绑定 → 完成探针永远 None → 悄悄退回读屏。
    同时先剥掉 Windows 盘符前多余的前导斜杠（如 ``/C:/Users/...``）。
    """
    cleaned = strip_windows_drive_leading_slash(directory)
    try:
        return os.path.realpath(cleaned)
    except OSError:
        return cleaned


def _squeeze(text: str) -> str:
    """去掉全部空白。

    库里存的是原样正文（带换行与缩进），调用方给的尾段是去空白之后的：TUI 输入框按
    框宽折行，同一段字在屏幕与库里断行的地方不一样，两边必须先摆到同一条坐标系上。
    """
    return "".join(text.split())


def _first_user_text(conn: sqlite3.Connection, session_id: str) -> str:
    """该会话**首条用户消息**的正文，去空白；读不出来返回空串，NEVER 抛。

    这是"哪一场是我"唯一有因果连接的证据：frago 起会话时提交的那份提示词，就是
    opencode 在这条会话下收到的第一条用户消息，正文原样、未被改写。

    两套表各在一处取：

    - 2.0 的正文挂在 ``session_message.data.text`` 上（用户消息不装 ``content``
      数组），故按 ``seq`` 取第一条 ``type == 'user'``；
    - 1.18 的正文在 ``part`` 表里，且一条消息可能被切成多个片段——实测首条片段常常
      是 opencode 自己注入的编辑器上下文，正文在后面那条，所以这一条消息的全部 text
      片段都要拼进来（注入片段带 ``synthetic`` 标记，按既有规矩丢掉）。

    只有 ``user`` 才算首条：2.0 的注入单列成 ``type == 'synthetic'`` 的消息，拿它
    当首条会把注入正文当成"人提交了什么"。
    """
    names = _table_names(conn) or frozenset()
    kind = _session_kind(conn, session_id)
    if kind == KIND_V2:
        if _V2_MESSAGE_TABLE not in names:
            return ""
        row = conn.execute(
            "SELECT data FROM session_message "
            "WHERE session_id = ? AND type = 'user' "
            "ORDER BY seq ASC, time_created ASC, id ASC LIMIT 1",
            (session_id,),
        ).fetchone()
        if not row:
            return ""
        text = _loads(row[0]).get("text")
        return _squeeze(text) if isinstance(text, str) else ""
    if kind != KIND_LEGACY:
        return ""
    if _LEGACY_MESSAGE_TABLE not in names or _LEGACY_PART_TABLE not in names:
        return ""
    rows = conn.execute(
        "SELECT id, data FROM message WHERE session_id = ? "
        "ORDER BY time_created ASC, id ASC",
        (session_id,),
    ).fetchall()
    first_user = next(
        (str(mid) for mid, raw in rows if _loads(raw).get("role") == "user"), None
    )
    if first_user is None:
        return ""
    chunks: list[str] = []
    for (raw,) in conn.execute(
        "SELECT data FROM part WHERE message_id = ? ORDER BY time_created ASC, id ASC",
        (first_user,),
    ).fetchall():
        data = _loads(raw)
        if data.get("type") != _TEXT_PART_TYPE or data.get("synthetic"):
            continue
        piece = data.get("text")
        if isinstance(piece, str):
            chunks.append(piece)
    return _squeeze("".join(chunks))


def _claim_candidate_rows(
    conn: sqlite3.Connection,
    directory: str,
    since_ms: int,
    names: frozenset[str],
) -> list[tuple[int, str]]:
    """同目录、创建时刻在锚点之后的会话行，按 ``(创建时刻, 编号)`` 升序。

    两套表都问，同一个编号在两套表里都有时只留创建更早的那条（升级当天的库里两套
    并存，实测同一个 id 会在 ``session`` 与 ``session_v2`` 里各有一行）。

    早先这一步是在 SQL 里 ``ORDER BY time_created ASC LIMIT 1`` 取一条，**现在不能
    这么取**：能定"哪一条是我"的东西（首条用户消息的正文）不在会话行上，SQL 挑出来
    的那一条未必是本次这一场。SQL 只能筛出候选，认哪一条由
    :func:`_first_user_text` 定；次序留着，只为在两场提示词一样时给出确定的结果。
    """
    candidates = [normalize_directory(directory)]
    if directory not in candidates:
        candidates.append(directory)
    found: dict[str, int] = {}
    for table in (_V2_SESSION_TABLE, _LEGACY_SESSION_TABLE):
        if table not in names:
            continue
        for candidate in candidates:
            for sid, created in conn.execute(
                f"SELECT id, time_created FROM {table} "  # noqa: S608 - 表名是常量
                "WHERE directory = ? AND time_created >= ?",
                (candidate, since_ms),
            ).fetchall():
                sid = str(sid)
                created = created if isinstance(created, int) else 0
                if sid not in found or created < found[sid]:
                    found[sid] = created
    return sorted((created, sid) for sid, created in found.items())


def claim_session(directory: str, since_ms: int, prompt_tail: str) -> str | None:
    """认领会话：同目录、创建时刻在 ``since_ms`` 之后、且**首条用户消息的正文里含
    ``prompt_tail``** 的那一条。

    opencode 不接受"用我给的 id 建会话"，只接受"续接这个 id"，所以身份是认领来的而
    不是指定的。会话行要到首轮提交那一刻才建，故时间窗从提交前一刻起算。

    判据 MUST 是"这场会话收到的第一句话，就是我这次提交的那句话"，不能是"锚点之后
    最早创建的那一条"。理由是本机实测出的两条时序：会话行落库的时刻与"谁是我"没有
    因果连接——落库延迟随提示词长度浮动到几十秒，同目录两场几乎同时提交时，**自己
    那一行可能还在库里看不见、而别人的行已经躺在那儿**。那一刻按"最早创建"挑，挑中
    的必然是别人：两场各认一次，两条绑定互换，页面上两场对话互串。反过来（自己的行
    先落库、别人后落库）按"最新"挑也一样挑错人。方向来回翻治不了这个病，因为病因
    不在方向。

    ``prompt_tail`` 是本次提交那份提示词去掉全部空白之后的末尾若干字符（见驱动里的
    ``_tail_marker``），与 :func:`_first_user_text` 同一套比法。

    挑不出来就返回 None：**宁可不认，也不认错人**。认不到只是让完成探针退回读屏这
    条既有的降级路，本轮照常跑完；认错人是两场对话的记录接到一起，人看不出来。

    一个编号只属于一个 frago 会话：已经认给别人的编号一律跳过（``taken`` 由调用方
    传进来，见 :func:`claim_and_bind`——已认名单 MUST 在互斥段里读，否则两场同时认领
    会挑中同一个编号）。

    **本函数不做互斥**（只读、不落盘）。要走完整条认领并落盘，用
    :func:`claim_and_bind`；单独调它只适合查询与单测。

    库不存在 / 表不存在 / 库只读或被独占，一律返回 None，NEVER 抛。
    """
    tail = _squeeze(prompt_tail)
    if not tail:
        # 提示词是空的（或只有空白）：这一次提交没有留下任何能区分"哪一场是我"的信息。
        # 此时唯一还挑得出来的判据就是"同目录、窗口内最早创建的那条"，而那正是上面
        # 说的会认错人的判据。宁可认不到（退回读屏），也不拿它去猜。
        logger.debug("opencode claim skipped: empty prompt tail")
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        return _pick_claim(conn, directory, since_ms, tail, _bound_ids(_load_bindings()))
    except sqlite3.Error as exc:
        logger.debug("opencode claim_session failed: %s", exc)
        return None
    finally:
        conn.close()


def _pick_claim(
    conn: sqlite3.Connection,
    directory: str,
    since_ms: int,
    tail: str,
    taken: set[str],
) -> str | None:
    """在候选行里挑第一条"首条用户消息含 ``tail``"的，挑不出来返回 None。"""
    names = _table_names(conn) or frozenset()
    for _created, sid in _claim_candidate_rows(conn, directory, since_ms, names):
        if sid in taken:
            continue
        if tail in _first_user_text(conn, sid):
            return sid
    return None


def session_exists(opencode_session_id: str) -> bool:
    """该会话在库里是否还在。

    库不可读时返回 True——不可读不等于不存在，NEVER 因为一次读失败就把一条好
    绑定清掉。两套表都问，任一处有就算在。
    """
    conn = _connect()
    if conn is None:
        return True
    names = _table_names(conn)
    if names is None or not names:
        # 读不动，或这个库里一张表都没有（不是一个 opencode 会话库）。两种情况都
        # 说不上"会话已被删"，保守答"在"。
        conn.close()
        return True
    try:
        for table in (_V2_SESSION_TABLE, _LEGACY_SESSION_TABLE):
            if table not in names:
                continue
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE id = ? LIMIT 1",  # noqa: S608 - 表名是常量
                (opencode_session_id,),
            ).fetchone()
            if row:
                return True
    except sqlite3.Error as exc:
        logger.debug("opencode session_exists failed: %s", exc)
        return True
    finally:
        conn.close()
    return False


_STANDALONE_SUPPORT: dict[str, bool] = {}
_STANDALONE_PROBE_TIMEOUT_S = 10.0


def _standalone_flag() -> str:
    """本机这份 opencode 认不认 ``--standalone``；不认或探测失败时返回空串。

    2.0 起 ``opencode session delete`` 也走客户端-服务端连接：不带 ``--standalone``
    时，若后台常驻服务端尚未启动，删一场会话就会顺手拉起一个永不自停的 ``opencode
    serve --service``。1.x 没有这个参数，故按可执行文件路径缓存探测一次 ``--help``。
    """
    from frago.compat import find_agent_cli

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


def delete_session(opencode_session_id: str) -> str:
    """叫 opencode 自己把这场会话删掉，回它吐出来的那句话。

    **这条命令是唯一一处从这个模块发起的写。** 它不由本模块的只读连接执行——那个
    连接照旧 ``mode=ro``，本模块照旧一条写语句都不发；动手的是 ``opencode session
    delete``，写它自己的库是它的事。

    不自己发 ``DELETE`` 的理由在 :mod:`frago.session.engine_cli`：这个库默认不强制
    外键，漏删的子表不报错，事件流水的序列号对不上时坏的是 opencode 自己的同步，
    而这些在界面上都表现为「删干净了」。

    2.0 起带上 ``--standalone``，避免删会话时顺手在后台拉起常驻的 ``opencode serve
    --service``（见 :func:`_standalone_flag`）。

    "本机已经没有了"这条**不在这里判**，判据在上游的 ``session_exists``；走到这儿
    还失败就是真失败，如实抛。
    """
    flag = _standalone_flag()
    argv = (
        ["session", "delete", flag, opencode_session_id]
        if flag
        else ["session", "delete", opencode_session_id]
    )
    return run_engine_command("opencode", argv).output


def session_directory(opencode_session_id: str) -> str | None:
    """该会话当初跑在哪个目录。会话库与认领账本都读不到时返回 None。

    优先读 SQLite 会话行（``session_v2`` / ``session``）的 ``directory``；
    若库读不出来或字段为空，回退反查 ``~/.frago/opencode-sessions.json`` 认领账本里的
    ``directory``。

    与 ``session_exists`` 分工：那个回答"还在不在"（库读不出来时保守答"在"），这个
    回答"在哪儿"（读不出来就是不知道）。两者 NEVER 合并成一个返回值。
    """
    conn = _connect()
    if conn is not None:
        names = _table_names(conn) or frozenset()
        row = None
        try:
            for table in (_V2_SESSION_TABLE, _LEGACY_SESSION_TABLE):
                if table not in names:
                    continue
                row = conn.execute(
                    f"SELECT directory FROM {table} WHERE id = ? LIMIT 1",  # noqa: S608
                    (opencode_session_id,),
                ).fetchone()
                if row:
                    break
        except sqlite3.Error as exc:
            logger.debug("opencode session_directory failed: %s", exc)
            row = None
        finally:
            conn.close()
        if row and isinstance(row[0], str) and row[0].strip():
            return str(row[0]).strip()
    return bound_directory(opencode_session_id)


def session_fingerprint(opencode_session_id: str) -> tuple[str, int, int, str, int] | None:
    """单场 opencode 会话的实时变更指纹：``(表系, session.time_updated, 末条更新时刻, 末条 id, 行数)``。

    用于 ``session_files`` 缓存失效判定：只查单场会话的轻量只读 SQLite 行与聚合游标，
    不扫描全库，WAL 模式下也能立即感知新工具调用或消息更新；读不到该会话时返回 None。
    """
    conn = _connect()
    if conn is None:
        return None
    try:
        kind = _session_kind(conn, opencode_session_id)
        if kind is None:
            return None
        sess_table = _V2_SESSION_TABLE if kind == KIND_V2 else _LEGACY_SESSION_TABLE
        sess_row = conn.execute(
            f"SELECT time_updated FROM {sess_table} WHERE id = ? LIMIT 1",  # noqa: S608
            (opencode_session_id,),
        ).fetchone()
        if not sess_row:
            return None
        session_updated = sess_row[0] if isinstance(sess_row[0], int) else 0
        if kind == KIND_V2:
            names = _table_names(conn) or frozenset()
            cur_row = conn.execute(
                "SELECT time_updated, id FROM session_message WHERE session_id = ? "
                "ORDER BY time_updated DESC, id DESC LIMIT 1",
                (opencode_session_id,),
            ).fetchone()
            cnt_row = conn.execute(
                "SELECT COUNT(*) FROM session_message WHERE session_id = ?",
                (opencode_session_id,),
            ).fetchone()
            if _V2_PART_TABLE in names:
                sp_cur = conn.execute(
                    f"SELECT time_updated, message_id || ':' || ordinal FROM {_V2_PART_TABLE} "  # noqa: S608
                    "WHERE session_id = ? ORDER BY time_updated DESC, message_id DESC, ordinal DESC LIMIT 1",
                    (opencode_session_id,),
                ).fetchone()
                sp_cnt = conn.execute(
                    f"SELECT COUNT(*) FROM {_V2_PART_TABLE} WHERE session_id = ?",  # noqa: S608
                    (opencode_session_id,),
                ).fetchone()
                if sp_cur and (
                    not cur_row
                    or (isinstance(sp_cur[0], int) and sp_cur[0] > (cur_row[0] or 0))
                ):
                    cur_row = sp_cur
                if sp_cnt and isinstance(sp_cnt[0], int):
                    base_cnt = cnt_row[0] if cnt_row and isinstance(cnt_row[0], int) else 0
                    cnt_row = (base_cnt + sp_cnt[0],)
        else:
            cur_row = conn.execute(
                "SELECT time_updated, id FROM part WHERE session_id = ? "
                "ORDER BY time_updated DESC, id DESC LIMIT 1",
                (opencode_session_id,),
            ).fetchone()
            cnt_row = conn.execute(
                "SELECT COUNT(*) FROM part WHERE session_id = ?",
                (opencode_session_id,),
            ).fetchone()
    except sqlite3.Error as exc:
        logger.debug("opencode session_fingerprint failed: %s", exc)
        return None
    finally:
        conn.close()
    cursor_updated = cur_row[0] if cur_row and isinstance(cur_row[0], int) else 0
    cursor_id = str(cur_row[1]) if cur_row else ""
    row_count = cnt_row[0] if cnt_row and isinstance(cnt_row[0], int) else 0
    return (kind, session_updated, cursor_updated, cursor_id, row_count)


def user_message_count(opencode_session_id: str) -> int | None:
    """只读统计该 opencode 会话中的非 synthetic 真人用户消息条数（两套表通吃）。

    供冷启动确认窗与四条件唯一单键 ``Enter`` 状态机核验 ``user_delta``；
    库不可读或会话不存在时返回 None，NEVER 抛异常。
    """
    conn = _connect()
    if conn is None:
        return None
    try:
        kind = _session_kind(conn, opencode_session_id)
        if kind == KIND_V2:
            rows = conn.execute(
                "SELECT type, data FROM session_message WHERE session_id = ? AND type = 'user'",
                (opencode_session_id,),
            ).fetchall()
            return sum(
                1 for mtype, raw in rows if not _v2_is_synthetic(str(mtype or ""), _loads(raw))
            )
        if kind == KIND_LEGACY:
            rows = conn.execute(
                "SELECT data FROM message WHERE session_id = ?",
                (opencode_session_id,),
            ).fetchall()
            return sum(1 for (raw,) in rows if _loads(raw).get("role") == "user")
        return None
    except sqlite3.Error as exc:
        logger.debug("opencode user_message_count failed: %s", exc)
        return None
    finally:
        conn.close()


# ── 本轮完成判定 ────────────────────────────────────────────────────
def _extract_tool_cards_from_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从 opencode 助手消息片段提取已完成且通过白名单校验的 ``frago (app )?ask`` 决策卡。"""
    from frago.decision_inbox.card_parser import extract_tool_decision_card_if_valid

    cards: list[dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "tool":
            continue
        state = part.get("state")
        if not isinstance(state, dict):
            continue
        status = str(state.get("status") or "").strip().lower()
        if status != "completed":
            continue
        tool_name = str(part.get("tool") or part.get("name") or "").strip()
        tool_input = state.get("input")
        raw_out = state.get("output")
        if raw_out is None:
            raw_content = state.get("content")
            if isinstance(raw_content, list):
                raw_out = "\n".join(
                    str(entry.get("text", ""))
                    for entry in raw_content
                    if isinstance(entry, dict) and entry.get("type") == "text"
                )
            elif raw_content is not None:
                raw_out = raw_content
        output_text = (
            raw_out
            if isinstance(raw_out, str)
            else json.dumps(raw_out, ensure_ascii=False)
            if raw_out is not None
            else ""
        )
        detail = extract_tool_decision_card_if_valid(
            tool_name, tool_input, output_text, is_error=False
        )
        if detail is not None:
            cards.append(detail)
    return cards


def _v2_turn_text_and_cards(
    conn: sqlite3.Connection,
    turn: list[tuple[str, dict[str, Any]]],
    *,
    names: frozenset[str] | None = None,
) -> tuple[str, tuple[dict[str, Any], ...]]:
    """聚合这批 v2 助手消息的 text 片段与工具决策卡（兼容 2.0–2.5 内嵌与 2.6+ ``session_part`` 表）。"""
    missing_inline_mids = [mid for mid, data in turn if not _v2_content(data)]
    parts_by_msg = (
        _v2_session_parts_by_message(conn, missing_inline_mids, names=names)
        if missing_inline_mids
        else {}
    )
    chunks: list[str] = []
    all_parts: list[dict[str, Any]] = []
    for mid, data in turn:
        inline_parts = _v2_content(data)
        source_parts = (
            inline_parts
            if inline_parts
            else [part for _ord, _tc, _tu, part in parts_by_msg.get(mid, ())]
        )
        all_parts.extend(
            _v2_normalize_part(p, "assistant")
            for p in source_parts
            if isinstance(p, dict)
        )
        for part in source_parts:
            if part.get("type") != _TEXT_PART_TYPE:
                continue
            if part.get("synthetic"):
                continue
            piece = part.get("text")
            if isinstance(piece, str) and piece.strip():
                chunks.append(piece.strip())
    return "\n".join(chunks).strip(), tuple(_extract_tool_cards_from_parts(all_parts))


def _v2_turn_text(
    conn: sqlite3.Connection,
    turn: list[tuple[str, dict[str, Any]]],
    *,
    names: frozenset[str] | None = None,
) -> str:
    text, _cards = _v2_turn_text_and_cards(conn, turn, names=names)
    return text


def _v2_latest_turn(conn: sqlite3.Connection, session_id: str) -> OpencodeTurn | None:
    """2.0+ 会话的本轮判定（兼容 2.6.3 独立 ``session_part`` 表）。

    轮次边界从 ``parentID`` 改由**次序**推出：最后一条真人打的 ``user`` 消息是锚点，
    它之后（下一个 ``user`` 之前）的 ``assistant`` 消息属于本轮。``synthetic`` 的
    user 消息是 opencode 自己注入的编辑器上下文，不当锚点——它一旦落在真人提问之后，
    拿它当锚点会让本轮一条助手消息都圈不到，本轮就永远判不出答完。
    """
    names = _table_names(conn) or frozenset()
    rows = _v2_rows(conn, session_id)
    anchor: int | None = None
    for index, (_mid, mtype, data) in enumerate(rows):
        if mtype == "user" and not _v2_is_synthetic(mtype, data):
            anchor = index
    if anchor is None:
        return None

    parent_id = rows[anchor][0]
    turn = [(mid, data) for mid, mtype, data in rows[anchor + 1 :] if mtype == "assistant"]

    final_message_id: str | None = None
    completed_at: int | None = None
    turn_error: str | None = None
    for idx, (mid, data) in enumerate(turn):
        msg_err = _extract_message_error(data)
        stamp = (data.get("time") or {}).get("completed")
        is_last = idx == len(turn) - 1
        finish = data.get("finish")
        if not isinstance(stamp, int):
            # 还在写：通常无完成时刻不算终结；但若末条已经带错误信封且非 tool-calls，也应立即止损报错。
            if msg_err and is_last and finish != FINISH_CONTINUES:
                final_message_id = mid
                turn_error = msg_err
            continue
        if finish == FINISH_CONTINUES:
            # 工具调用段：这一段确实写完了，但后面还有下一段。
            continue
        final_message_id = mid
        completed_at = stamp
        turn_error = msg_err

    turn_text, turn_cards = (
        ("", ()) if turn_error else _v2_turn_text_and_cards(conn, turn, names=names)
    )
    return OpencodeTurn(
        parent_id=parent_id,
        final_message_id=final_message_id,
        done=final_message_id is not None,
        text=turn_text,
        completed_at=completed_at,
        error=turn_error,
        tool_decision_cards=turn_cards,
    )


def latest_turn(opencode_session_id: str) -> OpencodeTurn | None:
    """读该会话最新一轮。轮次范围以 ``parentID`` 圈定，NEVER 靠时间猜。

    最新一条 ``role=="user"`` 的消息是本轮锚点；本轮的助手消息是全部
    ``parentID`` 指向它的消息。``done`` 的判据是本轮存在**带完成时刻、且结束标记不是
    ``tool-calls``** 的助手消息：完成时刻是"这一段写完了"的结构化证据，
    ``tool-calls`` 是唯一表示"后面还有下一段"的取值（理由见 ``FINISH_CONTINUES``）。
    库不存在 / 会话不存在 / 读失败一律返回 None。

    2.0 的会话在 :func:`_v2_latest_turn` 里单独走一遍：那套表没有 ``parentID``，
    轮次边界改由 ``seq`` 次序推出，片段也嵌在消息里。
    """
    conn = _connect()
    if conn is None:
        return None
    try:
        kind = _session_kind(conn, opencode_session_id)
        if kind == KIND_V2:
            return _v2_latest_turn(conn, opencode_session_id)
        if kind is None or _LEGACY_MESSAGE_TABLE not in (_table_names(conn) or frozenset()):
            return None
        rows = conn.execute(
            "SELECT id, data FROM message WHERE session_id = ? ORDER BY time_created ASC, id ASC",
            (opencode_session_id,),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.debug("opencode latest_turn message read failed: %s", exc)
        return None
    finally:
        conn.close()

    messages = [(str(mid), _loads(raw)) for mid, raw in rows]
    parent_id = next(
        (mid for mid, data in reversed(messages) if data.get("role") == "user"),
        None,
    )
    if parent_id is None:
        return None

    turn_messages = [
        (mid, data)
        for mid, data in messages
        if data.get("role") == "assistant" and data.get("parentID") == parent_id
    ]
    final_message_id: str | None = None
    completed_at: int | None = None
    turn_error: str | None = None
    for idx, (mid, data) in enumerate(turn_messages):
        msg_err = _extract_message_error(data)
        stamp = (data.get("time") or {}).get("completed")
        is_last = idx == len(turn_messages) - 1
        finish = data.get("finish")
        if not isinstance(stamp, int):
            # 还在写：通常无完成时刻不算终结；但若末条已经带错误信封且非 tool-calls，也应立即止损报错。
            if msg_err and is_last and finish != FINISH_CONTINUES:
                final_message_id = mid
                turn_error = msg_err
            continue
        if finish == FINISH_CONTINUES:
            # 工具调用段：这一段确实写完了，但后面还有下一段。
            continue
        final_message_id = mid
        completed_at = stamp
        turn_error = msg_err

    text, turn_cards = (
        ("", ())
        if turn_error
        else _turn_text_and_cards([mid for mid, _ in turn_messages])
    )
    return OpencodeTurn(
        parent_id=parent_id,
        final_message_id=final_message_id,
        done=final_message_id is not None,
        text=text,
        completed_at=completed_at,
        error=turn_error,
        tool_decision_cards=turn_cards,
    )


def _turn_text_and_cards(message_ids: list[str]) -> tuple[str, tuple[dict[str, Any], ...]]:
    """聚合这批助手消息下的 text 片段与工具决策卡，按 ``part.time_created`` 升序扫描。"""
    if not message_ids:
        return "", ()
    conn = _connect()
    if conn is None:
        return "", ()
    placeholders = ",".join("?" * len(message_ids))
    try:
        rows = conn.execute(
            f"SELECT data FROM part WHERE message_id IN ({placeholders}) "  # noqa: S608
            "ORDER BY time_created ASC, id ASC",
            tuple(message_ids),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.debug("opencode part read failed: %s", exc)
        return "", ()
    finally:
        conn.close()

    chunks: list[str] = []
    parsed_parts: list[dict[str, Any]] = []
    for (raw,) in rows:
        data = _loads(raw)
        if not data:
            continue
        parsed_parts.append(data)
        if data.get("type") != _TEXT_PART_TYPE:
            continue
        piece = data.get("text")
        if isinstance(piece, str) and piece.strip():
            chunks.append(piece.strip())
    return "\n".join(chunks).strip(), tuple(_extract_tool_cards_from_parts(parsed_parts))


def _turn_text(message_ids: list[str]) -> str:
    """聚合这批助手消息下的 text 片段，按 ``part.time_created`` 升序拼接。"""
    text, _cards = _turn_text_and_cards(message_ids)
    return text


# ── 增量片段读取 ────────────────────────────────────────────────────
@dataclass(frozen=True)
class PartCursor:
    """片段游标：已消费到 ``(time_updated, part_id)`` 这一点。

    维度是**更新时间**而不是创建时间。opencode 的写法是先插一个空壳片段、再把内容
    流式地 UPDATE 进去（实测 400 条抽样里 365 条创建后又被改写，文本片段最长滞后
    4.3 秒）。建在创建时间上，每个片段只会在"刚诞生、内容还是空的"那一刻被看见
    一次，之后填进来的正文与工具完成态永远越不过游标——实时流因此只吐得出一条
    工具调用。

    id 只做次序兜底，不参与筛选：取增量用 ``time_updated >=``（同一毫秒内多条更新
    用严格大于会漏），重复由 ``OpencodeTranscriptSource`` 侧的簿记抑制。
    """

    time_updated: int
    part_id: str


def latest_cursor(opencode_session_id: str) -> PartCursor | None:
    """该会话当前最末一次更新的位置（用来锚基线）。没有 / 读失败返回 None。

    2.0 的片段不再单独成表，锚点落在**消息行**上（``session_message.time_updated``）：
    正文是随消息一起被改写进去的，消息行的更新时刻就是"这一轮又写了什么"的时刻。
    """
    conn = _connect()
    if conn is None:
        return None
    try:
        kind = _session_kind(conn, opencode_session_id)
        if kind == KIND_V2:
            names = _table_names(conn) or frozenset()
            row = conn.execute(
                "SELECT time_updated, id FROM session_message WHERE session_id = ? "
                "ORDER BY time_updated DESC, id DESC LIMIT 1",
                (opencode_session_id,),
            ).fetchone()
            if _V2_PART_TABLE in names:
                sp_row = conn.execute(
                    f"SELECT time_updated, message_id || ':' || ordinal FROM {_V2_PART_TABLE} "  # noqa: S608
                    "WHERE session_id = ? ORDER BY time_updated DESC, message_id DESC, ordinal DESC LIMIT 1",
                    (opencode_session_id,),
                ).fetchone()
                if sp_row and (
                    not row or (isinstance(sp_row[0], int) and sp_row[0] > (row[0] or 0))
                ):
                    row = sp_row
        else:
            row = conn.execute(
                "SELECT time_updated, id FROM part WHERE session_id = ? "
                "ORDER BY time_updated DESC, id DESC LIMIT 1",
                (opencode_session_id,),
            ).fetchone()
    except sqlite3.Error as exc:
        logger.debug("opencode latest_cursor failed: %s", exc)
        return None
    finally:
        conn.close()
    if not row:
        return None
    updated = row[0] if isinstance(row[0], int) else 0
    return PartCursor(time_updated=updated, part_id=str(row[1]))


def parts_since(
    opencode_session_id: str, cursor: PartCursor | None
) -> tuple[list[dict[str, Any]], PartCursor | None]:
    """按 ``(time_updated, id)`` 升序取游标之后（含同刻）的片段，连带消息角色。

    每项形如 ``{"part": <片段 JSON>, "role": "assistant"|"user",
    "message_id": ..., "time_created": ..., "time_updated": ..., "part_id": ...}``。

    筛选用 ``>=`` 而非 ``>``：同一毫秒可以落多条更新，严格大于会把它们漏掉。代价是
    边界那一刻的片段会被反复取回，故调用方 MUST 自己记账去重。

    第二个返回值是新游标：即使全部片段都被上层过滤掉，游标也照样推进到最末一条，
    否则下一拍会把同一批再扫一遍。读失败返回 ``([], 原游标)``——不推进，下一拍重试。
    """
    conn = _connect()
    if conn is None:
        return [], cursor
    try:
        kind = _session_kind(conn, opencode_session_id)
    except sqlite3.Error as exc:
        logger.debug("opencode parts_since kind probe failed: %s", exc)
        conn.close()
        return [], cursor
    if kind == KIND_V2:
        try:
            items, trailing = _v2_part_items(
                conn,
                opencode_session_id,
                order="seq",
                since_updated=cursor.time_updated if cursor is not None else None,
            )
        except sqlite3.Error as exc:
            logger.debug("opencode v2 parts_since failed: %s", exc)
            return [], cursor
        finally:
            conn.close()
        return items, trailing or cursor

    sql = (
        "SELECT p.id, p.message_id, p.time_created, p.time_updated, p.data, m.data "
        "FROM part p JOIN message m ON m.id = p.message_id "
        "WHERE p.session_id = ? "
    )
    params: list[Any] = [opencode_session_id]
    if cursor is not None:
        sql += "AND p.time_updated >= ? "
        params.append(cursor.time_updated)
    sql += "ORDER BY p.time_updated ASC, p.id ASC"
    try:
        rows = conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.Error as exc:
        logger.debug("opencode parts_since failed: %s", exc)
        return [], cursor
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    new_cursor = cursor
    for part_id, message_id, created, updated, part_raw, message_raw in rows:
        created_int = created if isinstance(created, int) else 0
        updated_int = updated if isinstance(updated, int) else created_int
        new_cursor = PartCursor(time_updated=updated_int, part_id=str(part_id))
        part = _loads(part_raw)
        if not part:
            # data 损坏：位置照样吃掉（游标已推进），内容当不存在。
            continue
        message = _loads(message_raw)
        items.append(
            {
                "part": part,
                "role": message.get("role") or "assistant",
                "message_id": str(message_id),
                "time_created": created_int,
                "time_updated": updated_int,
                "part_id": str(part_id),
            }
        )
    return items, new_cursor


# ── 片段翻成记录：两个消费方共用的唯一一份规则 ──────────────────────
# 实时流（driver）与归档同步（opencode_sync）必须按同一套规则把片段翻成记录，
# 否则同一个会话在 WebSocket 上与在归档里长得不一样。规则是纯函数：只看片段本身，
# 不带 tmux 会话概念、不做任何去重簿记——"这条发过没有"是流式特有的问题，留在
# driver 的账本里解决。
PART_USER_TEXT = "user_text"
PART_TEXT = "text"
PART_TOOL_CALL = "tool_call"
PART_TOOL_RESULT = "tool_result"

# 片段类型：只有这两类进记录，其余（reasoning / step-start / step-finish）全丢。
_TOOL_PART_TYPE = "tool"
# 工具片段的完成态。只有进了完成态才发结果记录，否则拿到的是空 output。
_TOOL_ERROR_STATUS = "error"
_TOOL_DONE_STATUSES = frozenset({"completed", _TOOL_ERROR_STATUS})


def part_time(time_created: int) -> datetime:
    """片段的创建时刻（opencode 存的是毫秒）。异常值退回当下，NEVER 因此崩。"""
    try:
        return datetime.fromtimestamp(time_created / 1000)
    except (OverflowError, OSError, ValueError):
        return datetime.now()


@functools.lru_cache(maxsize=1)
def _hook_injection_pattern() -> re.Pattern[str] | None:
    """成对标记之间那段注入内容的匹配式（含标记本身）。

    标记从打包资源里取——桥接插件读的是同一个文件，NEVER 在这边另写一份字面量，
    否则改一处就漏另一处，剥离会静默失效。资源读不出来时返回 None（不剥），
    因为那时也无从判断哪段是注入。

    历史上用过的标记一并认：改名那天之前归档的会话里存的是旧标记，只认当前这对
    的话，那些会话的详情页会把注入内容当成用户自己打的字显示出来。
    """
    from frago.init.opencode_plugin import get_all_injection_markers

    try:
        pairs = get_all_injection_markers()
    except (OSError, ValueError, KeyError) as exc:
        logger.warning("frago injection markers unavailable: %s", exc)
        return None
    if not pairs:
        return None
    alternatives = "|".join(f"{re.escape(begin)}.*?{re.escape(end)}" for begin, end in pairs)
    return re.compile(alternatives, re.DOTALL)


def strip_hook_injection(text: str) -> str:
    """剥掉用户文本里被 frago-hook 标记包裹的全部注入段，返回剩下的正文。

    一条消息可能被注入多段（会话首轮会同时带 SessionStart 与 UserPromptSubmit
    两次注入），所以全部剥；剥完首尾空白一并去掉，正文为空就是空字符串。
    """
    pattern = _hook_injection_pattern()
    if pattern is None:
        return text.strip()
    return pattern.sub("", text).strip()


def part_payloads(
    item: dict[str, Any], session_id: str, *, include_user: bool = False
) -> list[tuple[str, dict[str, Any]]]:
    """把一个片段翻成 0~2 条 ``(种类, 归一化记录字典)``。

    记录字典就是 ``session.monitor`` 的 opencode adapter 的入参形状。种类只用来告诉
    调用方"这是文本还是工具调用还是工具结果"，adapter 不看它。

    规则：

    - assistant 的 ``text`` 片段 → 一条文本记录（内容是该片段当前的全文）；
    - ``synthetic`` 为真的 ``text`` 片段 → **丢弃**。那是 opencode 自己注入的编辑器
      上下文，不是答案，混进去等于把注入回显重新捡回来；
    - user 的 ``text`` 片段 → 仅当 ``include_user`` 为真时产出。实时流不要它（用户
      那半轮由主路径自己投递，重复投会在前端出现两遍），归档要它；
    - ``tool`` 片段 → 一条调用记录；该片段已进完成态时再追一条结果记录，消费方因此
      能先亮出"在调什么"再补上结果；
    - ``reasoning`` / ``step-start`` / ``step-finish`` / 其他 → 丢弃。
    """
    part = item["part"]
    role = item["role"]
    part_id = item["part_id"]
    base = {
        "session_id": session_id,
        "parent_uuid": item["message_id"],
        "timestamp": part_time(item["time_created"]),
        "role": "assistant",
    }
    kind = part.get("type")

    if kind == _TEXT_PART_TYPE:
        if part.get("synthetic"):
            return []
        text = part.get("text")
        if not isinstance(text, str) or not text.strip():
            # 空壳片段：内容还没 UPDATE 进来，等它被改写时再说。
            return []
        if role != "assistant":
            if not include_user:
                return []
            # 用户正文里混着 frago-hook 注入的行为守则（opencode 的桥接把它拼进
            # 消息正文，claude 那边落在独立的附件记录里所以天然不进归档）。剥掉，
            # 否则会话详情里每条用户消息都顶着一大段守则，真正的提问被淹没。
            text = strip_hook_injection(text)
            if not text:
                # 整条只有注入、没有真实提问：不产出步骤。
                return []
            return [
                (
                    PART_USER_TEXT,
                    {**base, "role": "user", "uuid": part_id, "content": text},
                )
            ]
        return [(PART_TEXT, {**base, "uuid": part_id, "content": text})]

    if kind == _TOOL_PART_TYPE:
        return _tool_part_payloads(part, base, part_id)

    return []


def _tool_part_payloads(
    part: dict[str, Any], base: dict[str, Any], part_id: str
) -> list[tuple[str, dict[str, Any]]]:
    """工具片段 → 调用记录（+ 已进完成态时的结果记录）。"""
    state = part.get("state")
    state = state if isinstance(state, dict) else {}
    call_id = part.get("callID") or part_id
    payloads: list[tuple[str, dict[str, Any]]] = [
        (
            PART_TOOL_CALL,
            {
                **base,
                "uuid": part_id,
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "name": part.get("tool") or "",
                        "input": state.get("input") if isinstance(state.get("input"), dict) else {},
                    }
                ],
            },
        )
    ]
    status = state.get("status")
    if status not in _TOOL_DONE_STATUSES:
        # 还在跑：结果那条留到它进完成态之后再说。
        return payloads
    is_error = status == _TOOL_ERROR_STATUS
    output = state.get("output")
    if is_error and not output:
        output = state.get("error")
    payloads.append(
        (
            PART_TOOL_RESULT,
            {
                **base,
                # 同一片段发两条记录，uuid 必须分开，否则按 uuid 去重会吃掉一条。
                "uuid": f"{part_id}:result",
                "content": "",
                "tool_results": [
                    {
                        "tool_use_id": call_id,
                        "content": output if isinstance(output, str) else "",
                        "is_error": is_error,
                    }
                ],
            },
        )
    )
    return payloads


# ── 全量读取（归档同步用） ──────────────────────────────────────────
@dataclass(frozen=True)
class OpencodeSessionRow:
    """会话库里的一行会话。标题是 opencode 自己生成的那条。"""

    session_id: str
    title: str
    directory: str
    time_created: int
    time_updated: int


def list_sessions() -> list[OpencodeSessionRow]:
    """列出库里全部会话，按最后活动时间降序。库不存在 / 读失败返回空列表。

    两套表并起来：升级当天的库里，1.18 的旧会话还在 ``session``，2.0 之后新建的
    全在 ``session_v2``。只看其中一张，另一些会话在归档与搜索里就凭空消失。
    """
    conn = _connect()
    if conn is None:
        return []
    names = _table_names(conn) or frozenset()
    rows: list[Any] = []
    try:
        for table in (_V2_SESSION_TABLE, _LEGACY_SESSION_TABLE):
            if table not in names:
                continue
            rows.extend(
                conn.execute(
                    f"SELECT id, title, directory, time_created, time_updated FROM {table}"  # noqa: S608 - 表名是常量
                ).fetchall()
            )
    except sqlite3.Error as exc:
        logger.debug("opencode list_sessions failed: %s", exc)
        return []
    finally:
        conn.close()

    sessions: list[OpencodeSessionRow] = []
    for sid, title, directory, created, updated in rows:
        created_int = created if isinstance(created, int) else 0
        sessions.append(
            OpencodeSessionRow(
                session_id=str(sid),
                title=title if isinstance(title, str) else "",
                directory=directory if isinstance(directory, str) else "",
                time_created=created_int,
                time_updated=updated if isinstance(updated, int) else created_int,
            )
        )
    sessions.sort(key=lambda row: (row.time_updated, row.session_id), reverse=True)
    return sessions


def list_sessions_by_ids(session_ids: Collection[str]) -> list[OpencodeSessionRow]:
    """按给定 session_id 集合精准查询 opencode 会话（只读，等价于 list_sessions 的子集）。"""
    ids = [sid for sid in dict.fromkeys(session_ids) if isinstance(sid, str) and sid]
    if not ids:
        return []
    conn = _connect()
    if conn is None:
        return []
    names = _table_names(conn) or frozenset()
    rows: list[Any] = []
    try:
        for table in (_V2_SESSION_TABLE, _LEGACY_SESSION_TABLE):
            if table not in names:
                continue
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"SELECT id, title, directory, time_created, time_updated"  # noqa: S608 - 表名是常量
                        f" FROM {table} WHERE id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
    except sqlite3.Error as exc:
        logger.debug("opencode list_sessions_by_ids failed: %s", exc)
        return []
    finally:
        conn.close()

    sessions: list[OpencodeSessionRow] = []
    for sid, title, directory, created, updated in rows:
        created_int = created if isinstance(created, int) else 0
        sessions.append(
            OpencodeSessionRow(
                session_id=str(sid),
                title=title if isinstance(title, str) else "",
                directory=directory if isinstance(directory, str) else "",
                time_created=created_int,
                time_updated=updated if isinstance(updated, int) else created_int,
            )
        )
    sessions.sort(key=lambda row: (row.time_updated, row.session_id), reverse=True)
    return sessions


def sessions_containing(terms: list[str]) -> set[str] | None:
    """哪些会话的片段里同时出现了这几个字面量。库读不出来时返回 None。

    这是**粗筛**，不是判定：片段的 ``data`` 是整块 JSON，工具输出里出现这个词也会命
    中。粗筛之后还要把命中的会话翻成统一记录，确认那个词确实落在对话正文里——两步都
    要有，只做粗筛会把工具输出当成人说的话。

    返回空集合与返回 None 是两回事：空集合是"查过了，一场都没有"，None 是"没查成"。
    调用方据此决定是退回全翻还是直接交白卷，NEVER 把两者混成同一个值。
    """
    if not terms:
        return set()
    conn = _connect()
    if conn is None:
        return None
    where = " AND ".join(["data LIKE ? ESCAPE '\\'"] * len(terms))
    params = [f"%{_like_escape(term)}%" for term in terms]
    names = _table_names(conn) or frozenset()
    hits: set[str] = set()
    try:
        for table in (_LEGACY_PART_TABLE, _V2_MESSAGE_TABLE, _V2_PART_TABLE):
            if table not in names:
                continue
            rows = conn.execute(
                f"SELECT DISTINCT session_id FROM {table} WHERE {where}",  # noqa: S608 - 表名是常量，占位符只由词数决定
                params,
            ).fetchall()
            hits.update(str(row[0]) for row in rows if row and row[0])
    except sqlite3.Error as exc:
        logger.debug("opencode sessions_containing failed: %s", exc)
        return None
    finally:
        conn.close()
    return hits


def _like_escape(term: str) -> str:
    """LIKE 的三个元字符转义。用户搜 ``100%`` 时 ``%`` 是要找的字，不是通配符。"""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def session_parts(opencode_session_id: str) -> list[dict[str, Any]]:
    """该会话的全部片段，按创建时间升序，形状与 ``parts_since`` 的元素一致。

    归档要的是"这个会话从头到尾发生了什么"，故按**创建**时间排（时间轴），而不是
    像实时流那样按更新时间取增量。读失败返回空列表，NEVER 抛。
    """
    conn = _connect()
    if conn is None:
        return []
    try:
        kind = _session_kind(conn, opencode_session_id)
    except sqlite3.Error as exc:
        logger.debug("opencode session_parts kind probe failed: %s", exc)
        conn.close()
        return []
    if kind == KIND_V2:
        try:
            items, _trailing = _v2_part_items(conn, opencode_session_id, order="created")
        except sqlite3.Error as exc:
            logger.debug("opencode v2 session_parts failed: %s", exc)
            return []
        finally:
            conn.close()
        return items
    try:
        rows = conn.execute(
            "SELECT p.id, p.message_id, p.time_created, p.time_updated, p.data, m.data "
            "FROM part p JOIN message m ON m.id = p.message_id "
            "WHERE p.session_id = ? "
            "ORDER BY p.time_created ASC, p.id ASC",
            (opencode_session_id,),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.debug("opencode session_parts failed: %s", exc)
        return []
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    for part_id, message_id, created, updated, part_raw, message_raw in rows:
        part = _loads(part_raw)
        if not part:
            continue
        created_int = created if isinstance(created, int) else 0
        message = _loads(message_raw)
        items.append(
            {
                "part": part,
                "role": message.get("role") or "assistant",
                "message_id": str(message_id),
                "time_created": created_int,
                "time_updated": updated if isinstance(updated, int) else created_int,
                "part_id": str(part_id),
            }
        )
    return items


def last_assistant_finish(opencode_session_id: str) -> str | None:
    """该会话最后一条助手消息的 ``finish``。没有助手消息 / 读失败返回 None。"""
    conn = _connect()
    if conn is None:
        return None
    try:
        kind = _session_kind(conn, opencode_session_id)
        if kind == KIND_V2:
            # v2 的助手消息靠行上的 ``type`` 认，角色不在 data 里（见 _v2_rows）。
            rows = [
                (data,)
                for _mid, mtype, data in _v2_rows(conn, opencode_session_id)
                if mtype == "assistant"
            ]
        else:
            rows = conn.execute(
                "SELECT data FROM message WHERE session_id = ? ORDER BY time_created ASC, id ASC",
                (opencode_session_id,),
            ).fetchall()
    except sqlite3.Error as exc:
        logger.debug("opencode last_assistant_finish failed: %s", exc)
        return None
    finally:
        conn.close()
    for (raw,) in reversed(rows):
        data = raw if isinstance(raw, dict) else _loads(raw)
        if kind != KIND_V2 and data.get("role") != "assistant":
            continue
        finish = data.get("finish")
        return finish if isinstance(finish, str) else None
    return None


# ── 身份映射 ────────────────────────────────────────────────────────
@contextmanager
def _bindings_locked() -> Iterator[bool]:
    """把映射文件上那一段"读 → 改 → 写"圈起来。``yield`` 出锁是否取到。

    取不到锁时 ``yield False`` 并把**为什么**记进 warning 日志，**不抛**：调用方
    接口上的既有语义是"失败=这一轮没认到"，而不是让异常逸出去打断一轮对话（映射
    文件不可写、库被独占，都只该是"这次没认到"）。

    ``yield False`` 不是"放行"——调用方 MUST 据此放弃这次写/认，见
    :func:`claim_and_bind` 与 :func:`put_binding` 各自的处理。静默跳过互斥会让两场
    同时认领照旧撞号，那正是要修的东西。

    锁文件在映射文件旁边（走 ``file_guard.locked_file(timeout_s=10.0)`` 带超时互斥），
    测试把 ``BINDINGS_PATH`` 或 ``_lock_path`` 指到临时/不可写路径时照常生效。
    """
    from frago.file_guard import FileLockTimeoutError, locked_file

    with _BINDINGS_LOCK:
        lock_hint = _lock_path()
        lock_target = (
            lock_hint.with_suffix("") if lock_hint.suffix == ".lock" else lock_hint
        )
        cm = locked_file(lock_target, timeout_s=10.0, exclusive=True)
        try:
            cm.__enter__()
        except (FileLockTimeoutError, OSError) as exc:
            logger.warning("opencode bindings lock unavailable: %s", exc)
            yield False
            return
        try:
            yield True
        finally:
            cm.__exit__(None, None, None)


def _lock_path() -> Path:
    """互斥用的旁挂锁文件路径。每次现取：``BINDINGS_PATH`` 会被测试改指。"""
    return BINDINGS_PATH.with_name(BINDINGS_PATH.name + ".lock")


def _load_bindings() -> dict[str, dict[str, Any]]:
    """读映射文件。不存在 / 损坏一律当"没有绑定"，NEVER 让调用方崩。"""
    try:
        raw = BINDINGS_PATH.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        logger.debug("opencode bindings file corrupt, treated as empty")
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {k: v for k, v in parsed.items() if isinstance(v, dict)}


def _bound_id(bindings: dict[str, dict[str, Any]], frago_session_id: str) -> str | None:
    """这份映射里该 frago 会话已认领的 opencode 编号；没有则 None。"""
    value = (bindings.get(frago_session_id) or {}).get("opencode_session_id")
    return value if isinstance(value, str) and value else None


def _bound_ids(bindings: dict[str, dict[str, Any]]) -> set[str]:
    """这份映射里已经认出去的全部 opencode 编号。"""
    out: set[str] = set()
    for entry in bindings.values():
        value = entry.get("opencode_session_id")
        if isinstance(value, str) and value:
            out.add(value)
    return out


def _save_bindings(bindings: dict[str, dict[str, Any]]) -> None:
    """先写临时文件再原子替换，避免半截文件把下次读取带崩。"""
    BINDINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(BINDINGS_PATH.parent), prefix=BINDINGS_PATH.name, suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(bindings, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, BINDINGS_PATH)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def bound_session_ids() -> set[str]:
    """映射表里已经认出去的 opencode 会话编号。

    认领时拿它排除：一个编号只属于一个 frago 会话。两场会话把同一个编号各认一遍，
    等于把两场对话的记录接到一起，页面上谁也认不出自己那一场。与 codex 那侧同一道
    闸（20261009 在 codex 上踩过：同目录里两场几乎同时起来，后起的那场认走了前一场
    正在写的那个编号）。

    认领那条路上 MUST 在互斥段里读（见 :func:`claim_and_bind`）：本函数自己读一次，
    两次认领各读一次就是两份不同的已认名单，那时这道闸等于不存在。
    """
    return _bound_ids(_load_bindings())


def get_binding(frago_session_id: str) -> str | None:
    """取该 frago 会话已认领的 opencode 会话 id；没有则 None。"""
    return _bound_id(_load_bindings(), frago_session_id)


def bound_directory(opencode_session_id: str) -> str | None:
    """从身份映射账本反查该 opencode 会话认领时记下的工作目录；没有则 None。"""
    if not opencode_session_id:
        return None
    for entry in _load_bindings().values():
        if entry.get("opencode_session_id") == opencode_session_id:
            directory = entry.get("directory")
            if isinstance(directory, str) and directory.strip():
                return directory.strip()
    return None


def _new_entry(
    frago_session_id: str, opencode_session_id: str, directory: str
) -> dict[str, Any]:
    """一条映射条目。directory 存归一化后的真实路径，与库里的取值同一坐标系。"""
    return {
        "frago_session_id": frago_session_id,
        "opencode_session_id": opencode_session_id,
        "directory": normalize_directory(directory),
        "claimed_at": int(time.time() * 1000),
    }


def claim_and_bind(
    frago_session_id: str, directory: str, since_ms: int, prompt_tail: str
) -> str | None:
    """认领并落盘，**整段一个动作**：读绑定 → 挑号 → 写绑定全程持锁。

    这三步早先是三次独立调用，中间没有任何互斥。两场会话同时认领时，两边各自读到
    同一份"还没有人认过"的映射、各自挑中同一个编号、各自写一份绑定进去，最终两条绑定
    指着同一个 opencode 会话——两场对话的记录就此接到一起（本机实测复现过）。文件本身
    不会被写坏（落盘是"临时文件 + ``os.replace``"），坏的是这一步的**读—改—写**没有
    串起来。

    互斥的两层见 ``_BINDINGS_LOCK``：``threading`` 锁挡本进程内的多线程，``flock``
    挡多个 frago 进程；单靠任何一层都不够。

    已有绑定、挑不出号、库读不动、锁取不到，一律返回 None。返回值是刚落盘的那个
    opencode 编号，认不到就是 None——调用方拿它省一次读文件，NEVER 拿它当"本轮是否
    落地"的判据。
    """
    with _bindings_locked() as locked:
        if not locked:
            # 取不到锁就不认。这里 MUST NOT 放行：没有互斥的认领正是"两场撞号"的成因，
            # 拿不到锁的这一次宁可退回读屏，也不去赌这一把。
            logger.warning(
                "opencode claim skipped for %s: bindings lock unavailable",
                frago_session_id,
            )
            return None
        bindings = _load_bindings()
        if _bound_id(bindings, frago_session_id) is not None:
            # 互斥段内再看一眼：段外那次检查与这次之间可能已经有别人给这条会话认过了。
            return None
        conn = _connect()
        if conn is None:
            return None
        try:
            tail = _squeeze(prompt_tail)
            if not tail:
                logger.debug("opencode claim skipped for %s: empty prompt tail", frago_session_id)
                return None
            claimed = _pick_claim(conn, directory, since_ms, tail, _bound_ids(bindings))
        except sqlite3.Error as exc:
            logger.debug("opencode claim_and_bind failed: %s", exc)
            return None
        finally:
            conn.close()
        if claimed is None:
            return None
        bindings[frago_session_id] = _new_entry(frago_session_id, claimed, directory)
        _save_bindings(bindings)
        return claimed


def put_binding(frago_session_id: str, opencode_session_id: str, directory: str) -> None:
    """写入映射。一旦建立就不再重认（重认会让两个会话记录互串）。

    与 :func:`drop_binding`、:func:`drop_bindings_pointing_at` 一样，都是对同一份文件
    做"读 → 改 → 写"，故都在这道锁下做：并发时后写的那一方读到的是**改前**的快照，
    会把先写的那一方刚写进去的条目整条抹掉（刚认到的绑定凭空消失）。
    """
    with _bindings_locked() as locked:
        if not locked:
            # 写映射这件事没有第二条路可走，也没有调用方接得住异常。照旧往下写，但把
            # "这一次没有互斥"记进日志——绝不静默。
            logger.warning("opencode binding written without the lock: %s", frago_session_id)
        bindings = _load_bindings()
        bindings[frago_session_id] = _new_entry(
            frago_session_id, opencode_session_id, directory
        )
        _save_bindings(bindings)


def drop_binding(frago_session_id: str) -> None:
    """清掉映射（如续接一个已被用户删除的 opencode 会话）。"""
    with _bindings_locked() as locked:
        if not locked:
            logger.warning("opencode binding dropped without the lock: %s", frago_session_id)
        bindings = _load_bindings()
        if bindings.pop(frago_session_id, None) is None:
            return
        _save_bindings(bindings)


def drop_bindings_pointing_at(opencode_session_id: str) -> list[str]:
    """清掉所有指向这场 opencode 会话的映射，回被清掉的 frago 会话编号。

    有人把一场 opencode 会话删掉之后，映射里那些还指着它的条目就永远匹配不上了。
    驱动那侧碰见失效映射会自己清（见 ``drivers/opencode.py`` 的自愈），但那是**下一次
    起会话时**才发生的事；在那之前，删掉的会话仍以「已认领」的样子留在映射里。人是
    主动删的，顺手摘干净。

    方向是"按 opencode 编号找 frago 编号"：映射的键是 frago 侧的编号，而人删的是引擎
    侧那一场，两边不是同一个编号空间，NEVER 拿删掉的那个编号直接去 ``pop`` 键。
    """
    with _bindings_locked() as locked:
        if not locked:
            logger.warning(
                "opencode bindings dropped without the lock: %s", opencode_session_id
            )
        bindings = _load_bindings()
        dropped = [
            key
            for key, entry in bindings.items()
            if entry.get("opencode_session_id") == opencode_session_id
        ]
        if not dropped:
            return []
        for key in dropped:
            del bindings[key]
        _save_bindings(bindings)
        return dropped
