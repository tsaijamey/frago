"""agy (Antigravity CLI) 会话记录的读取层。

agy 把自己的东西全部落在 ``~/.gemini/antigravity-cli/``（官方文档称 app data
directory）下，与 frago 相关的有三处：

``brain/<conversation_id>/.system_generated/logs/transcript_full.jsonl``
    完整未截断的会话原文，每行一条 JSON（同目录下另有一份精简版 ``transcript.jsonl``，
    会把较长的正文、思考、工具调用与系统注入截断为 ``<truncated N bytes>``）。
    **完成判定、答案抽取、实时流、展示与归档统一优先读取完整版**，仅在完整版缺失或
    尚未落盘字节时退回精简版（见 :func:`display_transcript_path`）。
    记录类型见 ``RECORD_*`` 那几条常量。
``conversation_summaries.db``
    一张 ``conversation_summaries`` 表，每个会话一行，含标题、工作目录、最后
    修改时刻。认领会话编号时读它的元数据列，这里**不读**内容。
``cache/last_conversations.json``
    形如 ``{工作目录: conversation_id}``。一个目录只记最近那一场会话，故它只是
    认领的线索之一，不作唯一依据。
``conversations/<conversation_id>.db``
    同一场会话的另一份表示，内容是 protobuf blob ``step_payload``。**本模块只从它
    里取一样东西**：这场会话用的是哪匹模型（见 :func:`session_model`）。其余一律不碰
    ——解析它要把 protobuf 反序列化出来，而 transcript.jsonl 已经把别的事实写成了
    明文 JSON。

身份问题与 codex / opencode 同一类：agy 没有「用调用方给的 id 新建会话」的开关，
编号由它自己分配，frago 只能在会话起来之后**认领**。认领结果落在
``~/.frago/agy-sessions.json``，与另外两家的映射文件同一套做法。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from frago.compat import file_uri_to_path, strip_windows_drive_leading_slash

logger = logging.getLogger(__name__)

# frago 侧的身份映射文件：frago 会话标识 → agy 原生会话编号。设备本地产物，
# 与 codex / opencode 的映射文件同级同规格。
_DEFAULT_BINDINGS_PATH = Path.home() / ".frago" / "agy-sessions.json"
BINDINGS_PATH = _DEFAULT_BINDINGS_PATH
_claim_lock = threading.RLock()
_bindings_cache_lock = threading.Lock()
# abs_path -> ((mtime_ns, size, ino), parsed_dict)
_bindings_cache: dict[str, tuple[tuple[int, int, int], dict[str, dict[str, Any]]]] = {}


def _bindings_path() -> Path:
    """身份映射账本路径：测试若显式 monkeypatch 了 ``BINDINGS_PATH`` 则从之；
    若设了 ``FRAGO_AGY_APP_DIR`` 隔离测试目录则落在该目录下；否则走 ``Path.home()``。
    """
    if BINDINGS_PATH != _DEFAULT_BINDINGS_PATH:
        return BINDINGS_PATH
    override = os.environ.get("FRAGO_AGY_APP_DIR")
    if override:
        return Path(override).expanduser() / "agy-sessions.json"
    return Path.home() / ".frago" / "agy-sessions.json"

# transcript.jsonl 的已知记录类型（``type`` 字段的取值）。
#
# 只列本模块要判的那几类；其余（``CONVERSATION_HISTORY`` 等）一律当背景。
RECORD_USER_INPUT = "USER_INPUT"
"""用户这一轮说的话。``content`` 里裹着 ``<USER_REQUEST>`` 与几段元数据。"""
RECORD_PLANNER = "PLANNER_RESPONSE"
"""模型这一拍的产出。带 ``tool_calls`` 表示还要动手，带 ``content`` 表示给话。"""

STATUS_ERROR = "ERROR"
STATUS_CANCELED_SET: frozenset[str] = frozenset(
    {"CANCELED", "CANCELLED", "INTERRUPTED", "HALTED"}
)
TURN_CANCELED_REASON = "turn_canceled_mid_thinking"
TURN_CANCELED_MESSAGE = "agy 思考中途被取消（turn_canceled_mid_thinking）"
"""``status`` 取这个值表示这一拍没跑通。

**它不等于"工具失败了"。** 实测（agy 1.3.5，2026-10-20）两种情形要分开看：

- 命令自己跑了但退出码非零（``exit 1``）→ 记录是 ``status: DONE``，失败信息在
  ``content`` 正文里。这不是"被拒"，模型拿到输出后照常往下走。
- 工具调用**在跑之前就被 hook 挡下** → 记录是 ``status: ERROR``，并带一个 ``error``
  字段，正文形如 ``tool call denied by pre-tool hook: …``。

判断"上一拍是不是刚被拒"，认的是后一种：``status == ERROR``。"""
RECORD_CONVERSATION_HISTORY = "CONVERSATION_HISTORY"
"""开场补记的一条历史回放标记：``source`` 为 SYSTEM、没有正文。翻时间线时跳过。"""
RECORD_SYSTEM_MESSAGE = "SYSTEM_MESSAGE"
"""系统消息。**两种来源共用这一个类型**：agy 自己发的通知（``source`` 为 ``SYSTEM``），
以及 hook 经 ``injectSteps`` 注进来的内容（``source`` 为 ``SYSTEM_SDK``，正文里带一句
``The following system message was injected by a … hook:``）。分得开才有意义——前者不是
任何人注入的，后者是 frago 自己的规则说的。"""
RECORD_EPHEMERAL_MESSAGE = "EPHEMERAL_MESSAGE"
"""一条**用完即弃**的注入。``source`` 为 ``SYSTEM_SDK``，正文就是注进来的原文，外面没有
任何包裹。

这是 ``injectSteps`` 里 ``ephemeralMessage`` 那一型的落盘形态（2026-10-14 在本机实测：
一条 ``{"ephemeralMessage": "PROBE-EPHEMERAL-99887"}`` 原样落成了这个类型的一条记录）。
**它带不来事件名**——正文里没有那句 ``injected by a … hook`` 标签，所以认它的路只有类型
本身。"""
RECORD_ERROR_MESSAGE = "ERROR_MESSAGE"
"""流式连接中断或上游接口报错时 agy 落下的错误记录（如 ``The stream was interrupted``）。"""

# 完成探针每次回读的字节数。transcript.jsonl 是整场会话的流水账，一轮里的
# 用户输入与模型几个回复永远贴在末尾，整读没必要。
_TAIL_BYTES = 256 * 1024


# ── 路径 ────────────────────────────────────────────────────────────
_ORIG_PATH_HOME = Path.home
_APP_DIR_CACHE_KEY: tuple[str, str, str, str] | None = None
_APP_DIR_CACHE_VAL: Path | None = None
_BRAIN_ROOT_PARENT: Path | None = None
_BRAIN_ROOT_CACHE_VAL: Path | None = None


def _app_dir_env_key() -> tuple[str, str, str, str]:
    return (
        os.environ.get("FRAGO_AGY_APP_DIR", ""),
        os.environ.get("HOME", ""),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
    )


def get_app_data_dir() -> Path:
    """agy 的应用数据目录（按环境变量签名缓存，消除高频 Path.home() 重复构造）。

    官方文档把它称为 app data directory，Antigravity CLI 在 POSIX 下是
    ``~/.gemini/antigravity-cli``。这里写死 CLI 那一份：frago 驱动的就是 CLI。
    ``FRAGO_AGY_APP_DIR`` 只给测试用，正常路径不设。
    在 Windows 平台优先探测 LOCALAPPDATA / APPDATA，避免主目录残留空目录短路；
    在所有候选目录均未创建时，Windows 默认回退到 %LOCALAPPDATA%（或 %APPDATA%）
    标准路径，POSIX 默认返回 ~/.gemini/antigravity-cli。
    """
    global _APP_DIR_CACHE_KEY, _APP_DIR_CACHE_VAL
    can_cache = Path.home == _ORIG_PATH_HOME
    env_key = _app_dir_env_key()
    if can_cache and env_key == _APP_DIR_CACHE_KEY and _APP_DIR_CACHE_VAL is not None:
        return _APP_DIR_CACHE_VAL

    override = env_key[0]
    if override:
        resolved = Path(override).expanduser()
        if can_cache:
            _APP_DIR_CACHE_KEY = env_key
            _APP_DIR_CACHE_VAL = resolved
        return resolved

    if sys.platform == "win32":
        # 1. 优先探测 Windows 标准环境变量路径是否存在
        for env_var in ("LOCALAPPDATA", "APPDATA"):
            val = os.environ.get(env_var)
            if val:
                cand = Path(val) / "Gemini" / "antigravity-cli"
                if cand.is_dir():
                    if can_cache:
                        _APP_DIR_CACHE_KEY = env_key
                        _APP_DIR_CACHE_VAL = cand
                    return cand

        # 2. 其次探测用户主目录下的 ~/.gemini/antigravity-cli
        default_dir = Path.home() / ".gemini" / "antigravity-cli"
        if default_dir.is_dir():
            if can_cache:
                _APP_DIR_CACHE_KEY = env_key
                _APP_DIR_CACHE_VAL = default_dir
            return default_dir

        # 3. 零先验未创建场景：Windows 默认回退标准 LOCALAPPDATA / APPDATA
        local_app_data = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if local_app_data:
            resolved = Path(local_app_data) / "Gemini" / "antigravity-cli"
        else:
            resolved = Path.home() / "AppData" / "Local" / "Gemini" / "antigravity-cli"
        if can_cache:
            _APP_DIR_CACHE_KEY = env_key
            _APP_DIR_CACHE_VAL = resolved
        return resolved

    default_dir = Path.home() / ".gemini" / "antigravity-cli"
    if can_cache:
        _APP_DIR_CACHE_KEY = env_key
        _APP_DIR_CACHE_VAL = default_dir
    return default_dir


def is_agy_present() -> bool:
    """agy 在这台机器上看起来装了没有。"""
    return get_app_data_dir().is_dir() or shutil.which("agy") is not None


def brain_root() -> Path:
    """会话原文的根目录（不创建；按 app data dir 缓存）。"""
    global _BRAIN_ROOT_PARENT, _BRAIN_ROOT_CACHE_VAL
    app_dir = get_app_data_dir()
    if app_dir == _BRAIN_ROOT_PARENT and _BRAIN_ROOT_CACHE_VAL is not None:
        return _BRAIN_ROOT_CACHE_VAL
    resolved = app_dir / "brain"
    _BRAIN_ROOT_PARENT = app_dir
    _BRAIN_ROOT_CACHE_VAL = resolved
    return resolved


def summaries_db_path() -> Path:
    """会话摘要库的位置。"""
    return get_app_data_dir() / "conversation_summaries.db"


def last_conversations_path() -> Path:
    """工作目录 → 最近一场会话编号的映射文件。"""
    return get_app_data_dir() / "cache" / "last_conversations.json"


def history_path() -> Path:
    """agy 输入历史流水（每次敲下回车即落一行含 ``timestamp`` / ``text`` / ``workspace``）。"""
    return get_app_data_dir() / "history.jsonl"


def _transcripts_dir(conversation_id: str) -> Path:
    """某场会话那两份转录所在的目录（不判断存在与否）。"""
    return brain_root() / conversation_id / ".system_generated" / "logs"


def transcript_path(conversation_id: str) -> Path:
    """``transcript.jsonl`` —— **agy 的精简版主账**（不判断存在与否）。

    换过位置的只是外层目录；文件名与中间那两节由 agy 自己固定。
    注意：agy 会把较长的 ``PLANNER_RESPONSE.content`` / ``thinking`` / ``tool_calls`` /
    ``USER_INPUT.content`` / ``SYSTEM_MESSAGE.content`` 在该文件中截断为
    ``<truncated N bytes>`` 并标记 ``truncated_fields``。读取正文、判定轮次终答、
    流式同步与冷备归档一律走 :func:`display_transcript_path` 优先读完整版。
    """
    return _transcripts_dir(conversation_id) / "transcript.jsonl"


def full_transcript_path(conversation_id: str) -> Path:
    """``transcript_full.jsonl`` —— 同一场会话那份**没被截过**的完整版（不判断存在与否）。

    agy 在每一步都会紧接 ``transcript.jsonl``（约 0.8ms 内）同步追加一份完整未截断的
    JSONL 行，行数与 ``step_index`` 和主账严格一一对应，不含 ``truncated_fields``。
    """
    return _transcripts_dir(conversation_id) / "transcript_full.jsonl"


def display_transcript_path(conversation_id: str) -> Path:
    """**AGY 会话唯一权威读取路径**：优先未截断的 ``transcript_full.jsonl``，缺失或尚未写入字节时退回 ``transcript.jsonl``。

    完成探针、终答抽取、实时流、渠道出站、工作台展示、冷备归档与认领核验统一走这里，
    防止长回复或工具参数被主账截断成 ``<truncated N bytes>``。
    """
    full = full_transcript_path(conversation_id)
    full_st = None
    try:
        full_st = full.stat()
        if full_st.st_size > 0:
            return full
    except OSError:
        full_st = None
    main = transcript_path(conversation_id)
    try:
        if main.stat().st_size > 0:
            return main
    except OSError:
        pass
    if full_st is not None:
        return full
    return main


def prefer_full_transcript_path(path: Path) -> Path:
    """若路径指向精简版 ``transcript.jsonl`` 且同目录存在非空 ``transcript_full.jsonl``，升级返回完整版路径。"""
    if path.name == "transcript.jsonl":
        sibling = path.with_name("transcript_full.jsonl")
        try:
            if sibling.is_file() and sibling.stat().st_size > 0:
                return sibling
        except OSError:
            pass
    return path


def find_session_file(conversation_id: str) -> Path | None:
    """定位 agy 会话的原始转录文件。找不到返回 None，NEVER 抛。

    单一事实源出口：优先返回未截断的 ``transcript_full.jsonl``（实时写入与完成判定、
    出站 mtime 门控、工作台流监听统一对齐该文件，消除截断与跨文件微秒竞态）；
    若完整版不存在或尚未写入字节但 ``transcript.jsonl`` 已存在，则退回精简版；
    若两份文件均尚未落盘但会话目录/记录已就绪（刚启动），预先返回完整版路径供监听挂载；
    定位不到会话目录或 Antigravity CLI 未安装时返回 None。
    """
    if not is_agy_present():
        return None
    full = full_transcript_path(conversation_id)
    primary = transcript_path(conversation_id)
    if full.is_file():
        try:
            if full.stat().st_size > 0 or not primary.is_file():
                return full
        except OSError:
            return full
    if primary.is_file():
        return primary
    if primary.parent.is_dir() or has_conversation(conversation_id):
        return full
    return None


def conversation_db_path(conversation_id: str) -> Path:
    """某场会话那份 protobuf 库的路径（不判断存在与否）。"""
    return get_app_data_dir() / "conversations" / f"{conversation_id}.db"


def brain_dir(conversation_id: str) -> Path:
    """某场会话在 brain/ 下的独立目录（不判断存在与否）。"""
    return brain_root() / conversation_id


def conversation_metadata_path() -> Path:
    """会话元数据缓存 JSON 的位置。"""
    return get_app_data_dir() / "cache" / "conversation_metadata.json"


def annotation_path(conversation_id: str) -> Path:
    """某场会话标题注解文件的位置（不判断存在与否）。"""
    return get_app_data_dir() / "annotations" / f"{conversation_id}.pbtxt"


def presence_lock_path(conversation_id: str) -> Path:
    """某场会话在线锁文件的位置（不判断存在与否）。"""
    return get_app_data_dir() / "presence" / f"{conversation_id}.lock"


def has_conversation(conversation_id: str) -> bool:
    """本机 agy 里还有没有这场会话的落盘痕迹（用于家族识别与删除前探测）。

    与 :func:`conversation_exists` 分工相反：后者在目录读不到时保守回 True（防误清好绑定），
    这里回答"这场到底在不在 agy 那边"——目录整个不在时回 False，免得把别家的裸 UUID
    全认成 agy。只要转录文件、brain 子目录、独立会话库或摘要库行任一存在，就认作是它。
    """
    app_dir = get_app_data_dir()
    if not app_dir.is_dir():
        return False
    if (
        full_transcript_path(conversation_id).exists()
        or transcript_path(conversation_id).exists()
        or brain_dir(conversation_id).is_dir()
        or conversation_db_path(conversation_id).exists()
    ):
        return True
    conn = _open_summaries()
    if conn is None:
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
            (conversation_id,),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def normalize_directory(directory: str) -> str:
    """把工作目录归一化到解析过软链接的真实路径。

    与 codex 侧同一个理由：agy 记的是它看到的那个目录，macOS 上 ``/tmp`` 是指向
    ``/private/tmp`` 的软链接，不归一化就会**静默**匹配不上。
    同时先剥掉 Windows 盘符前多余的前导斜杠（如 ``/C:/Users/...``）。
    """
    cleaned = strip_windows_drive_leading_slash(directory)
    try:
        return os.path.realpath(cleaned)
    except OSError:
        return cleaned


def conversation_exists(conversation_id: str) -> bool:
    """该会话的原文件还在不在。

    整个 brain 目录读不到时返回 True：读不到不等于会话没了，NEVER 因为一次读不到
    就清掉一条好绑定（与 codex / opencode 同一条原则）。
    """
    if not brain_root().is_dir():
        return True
    return (
        full_transcript_path(conversation_id).exists()
        or transcript_path(conversation_id).exists()
    )


def session_directory(conversation_id: str) -> str | None:
    """这场会话当初在哪个工作目录跑的。读不到时 None。

    O(1) 单场查询：优先直查摘要库 ``conversation_summaries.db`` 中指定会话的
    ``workspace_uris``，不触发全量 ``list_conversations()``；若摘要库尚未写入或
    冷启动恢复时被 agy 覆写为空串，再回退查 ``~/.frago/agy-sessions.json`` 认领账本里
    记下的 ``directory``。
    """
    conn = _open_summaries()
    if conn is not None:
        row = None
        try:
            row = conn.execute(
                "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (conversation_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            logger.debug("agy session_directory failed: %s", exc)
            row = None
        finally:
            conn.close()
        if row:
            workspace = _workspace_of(row[0])
            if workspace:
                return workspace
    return bound_directory(conversation_id)


# ── 记录读取 ────────────────────────────────────────────────────────
def _iter_records(path: Path, *, tail_bytes: int | None = None) -> list[dict[str, Any]]:
    """把一份 transcript 读成记录列表；坏行跳过。

    ``tail_bytes`` 给定时只回读末段，并丢弃第一条（很可能被切成半行）的残缺行。
    """
    try:
        if tail_bytes is None:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        else:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > tail_bytes:
                    fh.seek(size - tail_bytes)
                    chunk = fh.read()
                    _, _, chunk = chunk.partition(b"\n")
                else:
                    chunk = fh.read()
            lines = chunk.decode("utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.debug("agy transcript read failed for %s: %s", path, exc)
        return []
    records: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def read_records(path: Path) -> list[dict[str, Any]]:
    """把一份转录文件读成记录列表（坏行跳过）。读不动时空列表，NEVER 抛。

    **按路径读**，与 :func:`latest_turn` 按会话编号读是两回事：hook 触发时手里只有 agy
    递过来的 ``transcriptPath``，编号要另去别处换；而且那条路上读的还是**正在写**的那份
    文件，不能整读。
    """
    return _iter_records(path)


def _model_text(record: dict[str, Any]) -> str:
    """模型这一拍给的话；没给话（还在调工具）时是空串。"""
    content = record.get("content")
    return content.strip() if isinstance(content, str) else ""


def _is_final_model_turn(record: dict[str, Any]) -> bool:
    """这一拍是不是「本轮到此说完」。

    模型每一拍都写一条 ``PLANNER_RESPONSE``：带 ``tool_calls`` 的是「我还要动手」，
    带 ``content`` 且不带 ``tool_calls`` 的是「我说完了」。两者都可能同时带
    ``thinking``，故 ``thinking`` 不作为判据。

    这与工具步区分得开：工具步的 ``type`` 是那个工具自己的名字（实测见到
    ``SEARCH_WEB``），带 ``content`` 但是模型的工具产出，不是给用户的话。
    """
    if record.get("type") != RECORD_PLANNER:
        return False
    rec_status = str(record.get("status") or "").strip().upper()
    if rec_status in STATUS_CANCELED_SET or rec_status == STATUS_ERROR:
        return False
    if record.get("tool_calls"):
        return False
    return bool(_model_text(record))


@dataclass(frozen=True)
class AgyTurn:
    """从 transcript 读出的最新一轮。"""

    turn_id: str | None
    """本轮的锚点：那一条用户输入的 ``step_index``。每轮唯一，用作去重。"""

    done: bool
    """本轮是否已答完（用户输入之后出现了收尾的模型回复，或本轮被明确取消/中断）。"""

    text: str
    """本轮终答。"""

    error: str | None
    """若本轮末尾停在 SYSTEM ERROR_MESSAGE 或 PLANNER_RESPONSE CANCELED 且无后续推进，记录该错误文本；否则为 None。"""

    pending_bg_tasks: bool = False
    """本轮当前是否仍有尚未收到终态通知的后台任务或一次性 Timer。"""

    canceled: bool = False
    """本轮是否因 PLANNER_RESPONSE CANCELED/INTERRUPTED/HALTED 中途终止。"""

    turn_outcome: Literal["running", "completed", "canceled", "error"] = "running"
    """本轮结构化终态枚举：running / completed / canceled / error。"""

    pending_bg_task_ids: tuple[str, ...] = ()
    """本轮尚未收到终态通知的后台任务 ID 列表（供适配器检查任务日志双静默）。"""

    pending_bg_has_collab: bool = False
    """未销账后台任务中是否包含子代理（invoke_subagent）或工作流（run_workflow）等协作任务。"""

    has_pending_timers: bool = False
    """本轮是否仍有尚未到期的一次性 Timer。"""

    post_bg_tool_calls: bool = False
    """最近一次未销账普通后台任务启动后，模型是否已继续完成至少 1 次其他工具调用。"""

    tool_decision_cards: tuple[dict[str, Any], ...] = ()
    """本轮工具调用通过 ``frago (app )?ask`` 产出的结构化决策卡列表（按出现次序）。"""


def _read_full_step_content(conversation_id: str, step_index: Any) -> str | None:
    """定向回读 ``transcript_full.jsonl`` 中指定 ``step_index`` 的未截断 content；缺失或损坏时安全返回 None。"""
    if step_index is None:
        return None
    full_path = full_transcript_path(conversation_id)
    if not full_path.is_file():
        return None
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"step_index"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("step_index") == step_index:
                    val = rec.get("content")
                    return val if isinstance(val, str) else None
    except OSError:
        return None
    return None


_BG_TASK_START_RE = re.compile(r"Tool is running as a background task with task id:\s*(\S+)")
_BG_TASK_CRON_DESC_RE = re.compile(r"(?m)^\s*Task Description:\s*Cron:", re.IGNORECASE)
_BG_TASK_TIMER_DESC_RE = re.compile(r"(?m)^\s*Task Description:\s*Timer:", re.IGNORECASE)
_BG_TASK_DAEMON_DESC_RE = re.compile(
    r"(?im)(?:^\s*Task Description:\s*Daemon:|\"?is_?daemon\"?\s*[:=]\s*true\b)"
)
_BG_TASK_COLLAB_DESC_RE = re.compile(
    r"(?im)(?:^\s*Task Description:\s*(?:Subagent|Workflow):|\b(?:invoke_subagent|run_workflow|subagent-\S+)\b)"
)
_BG_TASK_COLLAB_CMD_RE = re.compile(
    r"(?i)\bfrago\s+(?:agent\b[^\n]*--wait\b|employee\s+(?:ask|invoke|clone)\b[^\n]*--wait\b|recipe\s+run\b)"
)
_BG_POLL_ONLY_TOOLS = frozenset(
    {
        "schedule",
        "manage_task",
        "command_status",
        "update_steps",
        "read_file",
        "view_file",
        "grep_search",
        "find_by_name",
        "list_dir",
    }
)
_BG_POLL_ONLY_RECORD_TYPES = frozenset(
    {
        "SCHEDULE",
        "MANAGE_TASK",
        "COMMAND_STATUS",
        "UPDATE_STEPS",
        "READ_FILE",
        "VIEW_FILE",
        "GREP_SEARCH",
        "FIND_BY_NAME",
        "LIST_DIR",
        # agy 把**所有**同步工具调用的返回都落成 `type: "GENERIC"`（收尾工具也是）。
        # 回执上的工具名只出现在上一条 PLANNER_RESPONSE 的 tool_calls 里，这一条
        # 记录本身不带名字——所以它不能单独算「模型又推进了一步」，否则 5 个只读/查询类
        # 工具的同步回执会把形态 B 误判成形态 A，60s 就抢跑收敛。
        # 是否真的推进由 planner 那条按工具名（_BG_POLL_ONLY_TOOLS）判。
        "GENERIC",
    }
)

DEFAULT_ABANDONED_BG_IDLE_TIMEOUT_S = 60.0
DEFAULT_PENDING_BG_IDLE_TIMEOUT_S = 600.0
PENDING_BG_IDLE_TIMEOUT_NOTE = (
    "agy 后台任务长时间未收到完成通知且终端已持续空闲、转录停止更新，"
    "已按安全上限结束本轮等待。请检查该后台命令是否已挂起或异常退出。"
)


def abandoned_bg_idle_timeout_s() -> float:
    """形态 A（已继续推进并交卷型）普通后台命令的双静默收敛宽限（默认 60s）。"""
    raw = os.environ.get("FRAGO_AGY_ABANDONED_BG_IDLE_TIMEOUT_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_ABANDONED_BG_IDLE_TIMEOUT_S


def pending_bg_idle_timeout_s() -> float:
    """形态 B（纯过渡播报等待型 / 子代理与工作流等待型）保守双静默兜底上限（默认 600s）。"""
    raw = os.environ.get("FRAGO_AGY_PENDING_BG_IDLE_TIMEOUT_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_PENDING_BG_IDLE_TIMEOUT_S


def pending_bg_task_log_path(conversation_id: str, task_id: str) -> Path:
    """返回指定后台任务 ID 对应的 agy 任务日志路径（不判断存在与否）。"""
    short_id = str(task_id or "").strip().rsplit("/", 1)[-1]
    return brain_dir(conversation_id) / ".system_generated" / "tasks" / f"{short_id}.log"


def pending_bg_dual_quiet_seconds(
    conversation_id: str,
    pending_task_ids: Sequence[str],
    *,
    transcript_file: Path | None = None,
    now_s: float | None = None,
) -> float | None:
    """计算「主转录文件」与「所有未销账后台任务日志」的双静默持续秒数。

    只要主转录或任意一个未销账任务日志有新写入，最新修改时间就会刷新、静默秒数归零，
    确保绝不掐断仍在活跃输出日志的正常后台构建、全量测试或长耗时任务。
    主转录不可读时返回 None。
    """
    tpath = (
        transcript_file
        if transcript_file is not None
        else display_transcript_path(conversation_id)
    )
    try:
        latest_mtime = float(tpath.stat().st_mtime)
    except OSError:
        return None
    for tid in pending_task_ids:
        if not tid:
            continue
        log_path = pending_bg_task_log_path(conversation_id, tid)
        with contextlib.suppress(OSError):
            if log_path.is_file():
                log_mtime = float(log_path.stat().st_mtime)
                if log_mtime > latest_mtime:
                    latest_mtime = log_mtime
    now_val = time.time() if now_s is None else float(now_s)
    return max(0.0, now_val - latest_mtime)
_BG_TASK_DONE_RE = re.compile(
    r'Task id "([^"]+)" (?:finished with result:|was canceled with result:|failed with)'
)
_BG_TASK_CANCEL_RE = re.compile(r'Task "([^"]+)" cancelled\.')
_BG_TASK_SYSTEM_SENDER_RE = re.compile(r"\bsender=(\S+/(?:task-\d+|subagent-\S+))\b")
_BG_TASK_STOPPED_ALL = "All your subagents and background tasks have been stopped"
_SYSTEM_MESSAGE_SEGMENT_SPLIT_RE = re.compile(
    r"(?=(?:^|\n)\[Message\]\s+(?:timestamp|sender|priority|content)=)"
)
_SYSTEM_MESSAGE_CONTENT_RE = re.compile(r"\bcontent=(.*)", re.DOTALL)
_BG_TASK_RUNNING_HEARTBEAT_RE = re.compile(
    r"\A\s*(?:"
    r"(?:Background\s+)?(?:command|task|subagent)\s+is\s+still\s+running\b"
    r"|Task\s+id\s+\"([^\"]+)\"\s+is\s+still\s+running\b"
    r")",
    re.IGNORECASE,
)
_BG_TASK_TERMINAL_PREFIX_RE = re.compile(
    r"\A\s*(?:Background\s+)?(?:command|task|subagent)\s+"
    r"(?:finished|exited|failed|completed|terminated|cancelled|canceled|killed)\b",
    re.IGNORECASE,
)


class _BgSystemEventKind(str, Enum):
    """``SYSTEM_MESSAGE`` 中后台任务通知分段的显式语义类别。"""

    STOPPED_ALL = "stopped_all"
    """服务重启等全局中止通知，清空全部挂起后台任务。"""

    RUNNING_HEARTBEAT = "running_heartbeat"
    """非终态运行中心跳/超时提醒（如 ``Background command is still running after <N>s:``）。"""

    TERMINAL_RESULT = "terminal_result"
    """显式终态通知（完成、失败、取消、退出等）。"""

    TIMER_OR_TRIGGER = "timer_or_trigger"
    """携带后台任务 ``sender`` 但非运行中心跳的触发/到期事件（如一次性 Timer 到期）。"""

    OTHER = "other"
    """与后台任务生命周期无关的系统消息。"""


@dataclass(frozen=True)
class _BgSystemEvent:
    """单条 ``[Message]`` 分段解析出的后台任务事件语义。"""

    kind: _BgSystemEventKind
    task_ids: tuple[str, ...] = ()


def _is_recurring_bg_task_start(content: str) -> bool:
    """判断 ``status == RUNNING`` 的后台任务启动记录是否属于周期型 Cron 调度任务。

    ``schedule`` 创建的周期型 Cron（``Task Description: Cron: ...``）在首次触发前可能静默
    等待十余分钟，不属于阻塞当前轮次的一次性后台命令；剥离之以消除首次触发前的假忙，
    同时不影响一次性 ``Timer``（``Task Description: Timer: ...``）与普通后台 shell 命令。
    """
    return bool(_BG_TASK_CRON_DESC_RE.search(content))


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


def _extract_tool_call_args(tool_call: Any) -> dict[str, Any]:
    if not isinstance(tool_call, dict):
        return {}
    for key in ("args", "arguments", "input", "parameters"):
        raw = tool_call.get(key)
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                continue
    return {}


def _is_daemon_tool_call(tool_call: Any) -> bool:
    """判断 ``PLANNER_RESPONSE.tool_calls`` 中的单条调用是否声明了 ``IsDaemon=true``。"""
    if not isinstance(tool_call, dict):
        return False
    if _is_truthy_flag(tool_call.get("IsDaemon")) or _is_truthy_flag(tool_call.get("is_daemon")):
        return True
    args = _extract_tool_call_args(tool_call)
    return _is_truthy_flag(args.get("IsDaemon")) or _is_truthy_flag(args.get("is_daemon"))


def _is_collab_tool_call(tool_call: Any) -> bool:
    """判断 ``PLANNER_RESPONSE.tool_calls`` 中的单条调用是否属于子代理、工作流或跨岗协作等待命令。"""
    if not isinstance(tool_call, dict):
        return False
    name = str(tool_call.get("name") or "").strip().lower()
    if ("subagent" in name) or ("workflow" in name):
        return True
    args = _extract_tool_call_args(tool_call)
    for key in ("CommandLine", "command_line", "command", "cmd"):
        val = args.get(key)
        if isinstance(val, str) and _BG_TASK_COLLAB_CMD_RE.search(val):
            return True
    return False


def _is_collab_bg_task_start(record: dict[str, Any], content: str, task_id: str = "") -> bool:
    """判断后台任务启动记录是否属于子代理（invoke_subagent）、工作流或 ``frago ... --wait`` 协作任务。"""
    rtype = str(record.get("type") or "").strip().upper()
    if "SUBAGENT" in rtype or "WORKFLOW" in rtype:
        return True
    if "/subagent-" in task_id or "workflow" in task_id.lower():
        return True
    if _BG_TASK_COLLAB_DESC_RE.search(content or "") or _BG_TASK_COLLAB_CMD_RE.search(content or ""):
        return True
    for container_key in ("args", "arguments", "metadata", "tool_call", "command"):
        container = record.get(container_key)
        if isinstance(container, str) and _BG_TASK_COLLAB_CMD_RE.search(container):
            return True
        if isinstance(container, dict):
            for key in ("CommandLine", "command_line", "command", "cmd"):
                val = container.get(key)
                if isinstance(val, str) and _BG_TASK_COLLAB_CMD_RE.search(val):
                    return True
    return False


def _is_daemon_bg_task_start(record: dict[str, Any], content: str) -> bool:
    """判断 ``status == RUNNING`` 的后台任务启动记录是否属于 ``IsDaemon=true`` 常驻进程（#160）。

    常驻后台服务（如 dev server / file watcher / tunnel）预期持续运行直至会话结束，
    不会在当前轮次内自行退出销账；将其从 ``pending_bg_tasks`` 豁免，避免拖死轮次判定。
    """
    if _is_truthy_flag(record.get("IsDaemon")) or _is_truthy_flag(record.get("is_daemon")):
        return True
    for container_key in ("args", "arguments", "metadata", "tool_call", "command"):
        container = record.get(container_key)
        if isinstance(container, dict) and (
            _is_truthy_flag(container.get("IsDaemon"))
            or _is_truthy_flag(container.get("is_daemon"))
        ):
            return True
    return bool(_BG_TASK_DAEMON_DESC_RE.search(content))


DEFAULT_TIMER_EXPIRY_GRACE_S = 30.0
_TIMER_DESC_VALUE_RE = re.compile(r"(?im)^\s*Task Description:\s*Timer:\s*([^,\n]+)")
_TIMER_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
    re.IGNORECASE,
)
_CREATED_AT_LINE_RE = re.compile(r"(?im)^\s*Created At:\s*(.+)$")


def _timer_expiry_grace_s() -> float:
    raw = os.environ.get("FRAGO_AGY_TIMER_EXPIRY_GRACE_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_TIMER_EXPIRY_GRACE_S


def _parse_timer_duration_seconds(
    content: str,
    *,
    planner_duration_s: float | None = None,
) -> float | None:
    """解析一次性 ``Timer:`` 后台任务的定时时长（秒）。支持 ``45s`` / ``3m`` / ``1m30s`` 等格式。"""
    match = _TIMER_DESC_VALUE_RE.search(content or "")
    if match:
        spec = match.group(1).strip()
        total = 0.0
        matched_any = False
        for num_raw, unit_raw in _TIMER_DURATION_TOKEN_RE.findall(spec):
            matched_any = True
            val = float(num_raw)
            unit = unit_raw.lower()
            if unit.startswith("h"):
                total += val * 3600.0
            elif unit.startswith("m"):
                total += val * 60.0
            else:
                total += val
        if matched_any and total > 0:
            return total
    if planner_duration_s is not None and planner_duration_s > 0:
        return float(planner_duration_s)
    return None


def _extract_planner_timer_duration(tool_call: Any) -> float | None:
    args = _extract_tool_call_args(tool_call)
    for key in ("DurationSeconds", "duration_seconds", "seconds"):
        val = args.get(key)
        if isinstance(val, int | float) and val > 0:
            return float(val)
    return None


def _extract_record_created_ts(record: dict[str, Any], content: str) -> float | None:
    dt = _parse_timestamp(record.get("created_at"))
    if dt is not None:
        return dt.timestamp()
    match = _CREATED_AT_LINE_RE.search(content or "")
    if match:
        dt2 = _parse_timestamp(match.group(1).strip())
        if dt2 is not None:
            return dt2.timestamp()
    return None


def _is_timer_bg_task_start(content: str) -> bool:
    """判断 ``status == RUNNING`` 的后台任务启动记录是否属于一次性轮询 ``Timer:``。"""
    return bool(_BG_TASK_TIMER_DESC_RE.search(content))


def _split_system_message_segments(content: str) -> list[str]:
    """将 ``SYSTEM_MESSAGE`` 按 ``[Message]`` 结构化分段拆分；无头标记时退化为整段。"""
    cleaned = content.strip()
    if not cleaned:
        return []
    parts = [part.strip() for part in _SYSTEM_MESSAGE_SEGMENT_SPLIT_RE.split(cleaned) if part.strip()]
    message_parts = [part for part in parts if part.startswith("[Message]")]
    return message_parts if message_parts else [cleaned]


def _extract_system_message_body(segment: str) -> str:
    """抽取单条 ``[Message]`` 分段的 ``content=`` 正文并剥离尾部的 ``</SYSTEM_MESSAGE>``。"""
    match = _SYSTEM_MESSAGE_CONTENT_RE.search(segment)
    body = match.group(1) if match else segment
    body = re.sub(r"\s*</SYSTEM_MESSAGE>\s*\Z", "", body)
    return body.strip()


def _classify_bg_system_segment(segment: str) -> _BgSystemEvent:
    """对单条 ``SYSTEM_MESSAGE`` 分段进行显式后台任务事件语义分类。"""
    content_match = _SYSTEM_MESSAGE_CONTENT_RE.search(segment)
    has_structured_body = content_match is not None
    body = _extract_system_message_body(segment)
    if _BG_TASK_STOPPED_ALL in body:
        return _BgSystemEvent(_BgSystemEventKind.STOPPED_ALL)

    sender_match = _BG_TASK_SYSTEM_SENDER_RE.search(segment)
    sender_task_id = sender_match.group(1) if sender_match else None

    heartbeat_match = _BG_TASK_RUNNING_HEARTBEAT_RE.match(body)
    if heartbeat_match:
        hb_ids: list[str] = []
        if sender_task_id:
            hb_ids.append(sender_task_id)
        explicit_id = heartbeat_match.group(1)
        if explicit_id and explicit_id not in hb_ids:
            hb_ids.append(explicit_id)
        return _BgSystemEvent(_BgSystemEventKind.RUNNING_HEARTBEAT, tuple(hb_ids))

    if has_structured_body:
        for pattern in (_BG_TASK_DONE_RE, _BG_TASK_CANCEL_RE):
            head_match = pattern.match(body)
            if head_match:
                return _BgSystemEvent(_BgSystemEventKind.TERMINAL_RESULT, (head_match.group(1),))
        if _BG_TASK_TERMINAL_PREFIX_RE.match(body) and sender_task_id:
            return _BgSystemEvent(_BgSystemEventKind.TERMINAL_RESULT, (sender_task_id,))
        if sender_task_id:
            return _BgSystemEvent(_BgSystemEventKind.TIMER_OR_TRIGGER, (sender_task_id,))
        return _BgSystemEvent(_BgSystemEventKind.OTHER)

    terminal_ids: list[str] = []
    for pattern in (_BG_TASK_DONE_RE, _BG_TASK_CANCEL_RE):
        for match in pattern.finditer(body):
            tid = match.group(1)
            if tid not in terminal_ids:
                terminal_ids.append(tid)
    if (
        _BG_TASK_TERMINAL_PREFIX_RE.match(body)
        and sender_task_id
        and sender_task_id not in terminal_ids
    ):
        terminal_ids.append(sender_task_id)
    if terminal_ids:
        return _BgSystemEvent(_BgSystemEventKind.TERMINAL_RESULT, tuple(terminal_ids))

    if sender_task_id:
        return _BgSystemEvent(_BgSystemEventKind.TIMER_OR_TRIGGER, (sender_task_id,))

    return _BgSystemEvent(_BgSystemEventKind.OTHER)


def _update_pending_bg_tasks(
    record: dict[str, Any],
    pending: set[str],
    *,
    pending_timers: set[str] | None = None,
    cron_task_ids: set[str] | None = None,
    daemon_task_ids: set[str] | None = None,
    is_daemon_hint: bool = False,
) -> bool:
    """按单条记录推进本轮后台任务与一次性 Timer 集合，并返回是否收到非终态运行中心跳提醒。

    入集分流：
    - 周期型 ``Cron:``：仅登记到 ``cron_task_ids``（不阻塞轮次）；
    - 常驻后台命令 ``IsDaemon=true``：仅登记到 ``daemon_task_ids``（不阻塞轮次，#160）；
    - 一次性轮询 ``Timer:``：登记到 ``pending_timers``（若传入；否则退回 ``pending``）；
      当任一真实后台任务收到 ``TERMINAL_RESULT`` 或非 Cron/Daemon 触发器唤醒模型时，
      此前排队的孤儿轮询 Timer 随唤醒一并作废清空（若模型还需继续等，会在下一拍重建新 Timer）；
    - 普通一次性后台命令 / 子代理：登记到 ``pending``，仅在其自身 ``TERMINAL_RESULT`` /
      显式完结或 ``STOPPED_ALL`` 时销账，严禁因其他任务完结或心跳提醒而被误清。

    消费 ``SYSTEM_MESSAGE`` 时按 ``[Message]`` 分段做显式事件语义分流：
    - ``RUNNING_HEARTBEAT``：严禁销账，保持任务留在 ``pending`` / ``pending_timers`` 中，
      并返回 ``True`` 以指示上层清空此前缓存的过渡播报文本；
    - ``TERMINAL_RESULT``：按语义执行 ``pending.discard``，同时清空失效的 ``pending_timers``；
    - ``TIMER_OR_TRIGGER``：按语义执行 ``discard``；若并非纯周期 ``Cron:`` / ``Daemon`` 触发，
      一并清空早先遗留的 ``pending_timers``；
    - ``STOPPED_ALL``：清空全部挂起后台任务与 ``pending_timers``。
    """
    record_type = record.get("type")
    if record_type == RECORD_CONVERSATION_HISTORY:
        # 跨进程续接会话回放边界：此前进程遗留的后台任务与 Timer 全部失效归零
        pending.clear()
        if pending_timers is not None:
            pending_timers.clear()
        if cron_task_ids is not None:
            cron_task_ids.clear()
        if daemon_task_ids is not None:
            daemon_task_ids.clear()
        return False

    content = record.get("content")
    if not isinstance(content, str) or not content:
        return False
    if record.get("status") == "RUNNING":
        match = _BG_TASK_START_RE.search(content)
        if match:
            tid = match.group(1)
            if _is_recurring_bg_task_start(content):
                if cron_task_ids is not None:
                    cron_task_ids.add(tid)
            elif is_daemon_hint or _is_daemon_bg_task_start(record, content):
                if daemon_task_ids is not None:
                    daemon_task_ids.add(tid)
            elif pending_timers is not None and _is_timer_bg_task_start(content):
                pending_timers.add(tid)
            else:
                pending.add(tid)
            return False
    if record_type == RECORD_PLANNER:
        # 模型自身发言（含过渡播报末尾可能粘连的 fused 文本）不执行任务销账，
        # 留待紧随其后的独立 SYSTEM_MESSAGE 记录触发销账并作废过渡播报。
        return False
    if record_type == RECORD_SYSTEM_MESSAGE:
        saw_heartbeat = False
        for segment in _split_system_message_segments(content):
            event = _classify_bg_system_segment(segment)
            if event.kind == _BgSystemEventKind.STOPPED_ALL:
                pending.clear()
                if pending_timers is not None:
                    pending_timers.clear()
            elif event.kind == _BgSystemEventKind.RUNNING_HEARTBEAT:
                saw_heartbeat = True
            elif event.kind == _BgSystemEventKind.TERMINAL_RESULT:
                for task_id in event.task_ids:
                    pending.discard(task_id)
                    if pending_timers is not None:
                        pending_timers.discard(task_id)
                    if daemon_task_ids is not None:
                        daemon_task_ids.discard(task_id)
                if pending_timers is not None and pending_timers:
                    # 被盯梢的后台任务已终结并唤醒模型；此前为轮询而设的 Timer 已成孤儿，随唤醒一并作废。
                    pending_timers.clear()
            elif event.kind == _BgSystemEventKind.TIMER_OR_TRIGGER:
                for task_id in event.task_ids:
                    pending.discard(task_id)
                    if pending_timers is not None:
                        pending_timers.discard(task_id)
                if pending_timers is not None and pending_timers:
                    exempt_ids = set(cron_task_ids or ()) | set(daemon_task_ids or ())
                    is_pure_exempt_trigger = bool(
                        exempt_ids
                        and event.task_ids
                        and all(tid in exempt_ids for tid in event.task_ids)
                    )
                    if not is_pure_exempt_trigger:
                        pending_timers.clear()
        return saw_heartbeat
    if _BG_TASK_STOPPED_ALL in content:
        pending.clear()
        if pending_timers is not None:
            pending_timers.clear()
        return False
    for match in _BG_TASK_DONE_RE.finditer(content):
        tid = match.group(1)
        pending.discard(tid)
        if pending_timers is not None:
            pending_timers.discard(tid)
        if daemon_task_ids is not None:
            daemon_task_ids.discard(tid)
    for match in _BG_TASK_CANCEL_RE.finditer(content):
        tid = match.group(1)
        pending.discard(tid)
        if pending_timers is not None:
            pending_timers.discard(tid)
        if daemon_task_ids is not None:
            daemon_task_ids.discard(tid)
    return False


_POLL_CACHE_MAX_ENTRIES = 256
_poll_cache_lock = threading.Lock()
_LATEST_TURN_CACHE: OrderedDict[
    str, tuple[tuple[int, int, int], float | None, AgyTurn | None]
] = OrderedDict()
_SESSION_MODEL_CACHE: OrderedDict[str, tuple[tuple[int, int, int, int, int], str | None]] = (
    OrderedDict()
)


def clear_poll_caches() -> None:
    """清空 transcript / protobuf 轮询缓存（供测试或显式刷新使用）。"""
    with _poll_cache_lock:
        _LATEST_TURN_CACHE.clear()
        _SESSION_MODEL_CACHE.clear()


def _cache_get(cache: OrderedDict[str, tuple[Any, Any]], key: str, sig: Any) -> tuple[bool, Any]:
    with _poll_cache_lock:
        entry = cache.get(key)
        if entry is None or entry[0] != sig:
            return False, None
        cache.move_to_end(key)
        return True, entry[1]


def _cache_put(cache: OrderedDict[str, tuple[Any, Any]], key: str, sig: Any, value: Any) -> None:
    with _poll_cache_lock:
        cache[key] = (sig, value)
        cache.move_to_end(key)
        while len(cache) > _POLL_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)


def _latest_turn_cache_get(key: str, sig: tuple[int, int, int]) -> tuple[bool, AgyTurn | None]:
    with _poll_cache_lock:
        entry = _LATEST_TURN_CACHE.get(key)
        if entry is None or entry[0] != sig:
            return False, None
        next_expiry = entry[1]
        if next_expiry is not None and time.time() >= next_expiry:
            return False, None
        _LATEST_TURN_CACHE.move_to_end(key)
        return True, entry[2]


def _latest_turn_cache_put(
    key: str,
    sig: tuple[int, int, int],
    next_expiry: float | None,
    value: AgyTurn | None,
) -> None:
    with _poll_cache_lock:
        _LATEST_TURN_CACHE[key] = (sig, next_expiry, value)
        _LATEST_TURN_CACHE.move_to_end(key)
        while len(_LATEST_TURN_CACHE) > _POLL_CACHE_MAX_ENTRIES:
            _LATEST_TURN_CACHE.popitem(last=False)


def _record_tool_call_id(record: dict[str, Any]) -> str:
    for key in ("tool_call_id", "call_id", "toolCallId"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_daemon_from_planner_context(
    record: dict[str, Any],
    *,
    daemon_call_ids: set[str],
    pending_cmd_daemon_flags: list[bool],
) -> bool:
    """结合紧邻前序 ``PLANNER_RESPONSE.tool_calls`` 判断当前后台工具步是否 ``IsDaemon=true``。"""
    call_id = _record_tool_call_id(record)
    if call_id:
        if call_id in daemon_call_ids:
            return True
        if pending_cmd_daemon_flags:
            pending_cmd_daemon_flags.pop(0)
        return False
    if pending_cmd_daemon_flags:
        return pending_cmd_daemon_flags.pop(0)
    return False


def latest_turn(conversation_id: str) -> AgyTurn | None:
    """读该会话最新一轮的完成状态与终答。定位不到 / 读不出时返回 None。

    判据是**用户输入之后有没有收尾的模型回复，且本轮没有尚未完结的后台任务**：
    1. 模型说完话之后 agy 还会补记别的行，按最后一行判会永远判不出答完。
    2. 当命令超过 ``WaitMsBeforeAsync`` 转入后台（``status == "RUNNING"``）时，agy 强制
       模型先输出一条不带 ``tool_calls`` 的过渡播报并结束当前小拍、挂起等待后台完成回调；
       若本轮仍有未收到完成通知的后台任务，或者是后台任务刚回调、模型还没给出回调后的新回复，
       本轮都尚未完结。
    3. 轻量元数据缓存（#160）：按 ``(mtime_ns, size, ino)`` 缓存解析结果，长等待轮询期间文件
       无变化时 O(1) 返回，消除重复全量 JSON 解析带来的高 CPU 占用。
    回读窗口先走 ``_TAIL_BYTES``（256KB）快速路径；若单轮长输出将最后一条 ``USER_INPUT``
    挤出初始窗口，则按倍增窗口（512KB → 1MB → … → 整文件）向上扩读重试，直至找到最近一条
    用户输入，或确认全文件确无用户输入记录后再返回 None（下游在未确定态下退回读屏信号）。
    读取源统一走 :func:`display_transcript_path`（优先未截断的 ``transcript_full.jsonl``，
    缺失时退回 ``transcript.jsonl``），防止长回复、工具参数或系统通知被截断为
    ``<truncated N bytes>``。
    """
    path = display_transcript_path(conversation_id)
    cache_key = str(path)
    try:
        st = path.stat()
    except OSError:
        with _poll_cache_lock:
            _LATEST_TURN_CACHE.pop(cache_key, None)
        return None
    file_size = int(st.st_size)
    if file_size <= 0:
        with _poll_cache_lock:
            _LATEST_TURN_CACHE.pop(cache_key, None)
        return None

    stat_sig = (int(st.st_mtime_ns), file_size, int(st.st_ino))
    hit, cached_turn = _latest_turn_cache_get(cache_key, stat_sig)
    if hit:
        return cached_turn

    window = _TAIL_BYTES
    records: list[dict[str, Any]] = []
    last_user_pos: int | None = None
    last_user_step: Any = None
    degraded_from_full = False
    while True:
        exhausted = window >= file_size
        records = _iter_records(path, tail_bytes=None if exhausted else window)
        last_user_pos = None
        last_user_step = None
        for position, record in enumerate(records):
            if record.get("type") == RECORD_USER_INPUT:
                last_user_pos = position
                last_user_step = record.get("step_index")
        if last_user_pos is not None:
            break
        if exhausted:
            # 完整版转录损坏或尚未落出有效记录时，优雅退回同目录精简版 transcript.jsonl
            if not degraded_from_full and path.name == "transcript_full.jsonl":
                fallback = transcript_path(conversation_id)
                if fallback != path:
                    try:
                        fb_st = fallback.stat()
                    except OSError:
                        fb_st = None
                    if fb_st is not None and int(fb_st.st_size) > 0:
                        path = fallback
                        file_size = int(fb_st.st_size)
                        window = _TAIL_BYTES
                        degraded_from_full = True
                        continue
            if not degraded_from_full:
                _latest_turn_cache_put(cache_key, stat_sig, None, None)
            return None
        window *= 2
        try:
            st = path.stat()
            file_size = int(st.st_size)
            if not degraded_from_full:
                stat_sig = (int(st.st_mtime_ns), file_size, int(st.st_ino))
        except OSError:
            return None

    # 只在**最后一条**用户输入之后找收尾回复。上一轮那次收尾也在同一个窗口里，
    # 不划这条线的话，第二轮刚提交就会被判成"已经答完"，取回上一轮的答案。
    final_text: str | None = None
    terminal_error: str | None = None
    canceled = False
    pending_bg_tasks: set[str] = set()
    pending_collab_ids: set[str] = set()
    pending_timers: set[str] = set()
    pending_timer_deadlines: dict[str, float | None] = {}
    cron_task_ids: set[str] = set()
    daemon_task_ids: set[str] = set()
    daemon_call_ids: set[str] = set()
    collab_call_ids: set[str] = set()
    pending_cmd_daemon_flags: list[bool] = []
    pending_cmd_collab_flags: list[bool] = []
    planner_timer_durations: list[float] = []
    post_bg_tool_calls = False
    timer_grace_s = _timer_expiry_grace_s()
    from frago.decision_inbox.card_parser import (
        extract_tool_decision_card_if_valid,
        is_frago_ask_command,
    )

    _cmd_tool_names = frozenset(
        {
            "bash",
            "run_command",
            "terminal",
            "shell",
            "command",
            "exec_command",
            "shell_command",
            "local_shell",
        }
    )
    _ask_tool_name_re = re.compile(r"(?:^|[._:/-])ask(?:$|[._:/-])", re.IGNORECASE)
    _cmd_exit_line_re = re.compile(r"(?m)^Command exited with code (\d+)\.\s*$")

    def _is_cmd_or_ask_tool(name: str) -> bool:
        norm = str(name or "").strip().lower()
        if ":" in norm:
            norm = norm.rsplit(":", 1)[-1]
        return bool(norm in _cmd_tool_names or _ask_tool_name_re.search(norm))

    turn_tool_calls_by_id: dict[str, tuple[str, Any]] = {}
    # 按当前 PLANNER_RESPONSE 批记录完整调用队列 [(tc_id, tc_name, tc_args)]，
    # 既支持按顺序配对无 call_id 的 TOOL_RESULT/GENERIC，也支持命令步并发乱序时精确找回 shell 调用。
    pending_batch_calls: list[tuple[str, str, Any]] = []
    turn_tool_cards: list[dict[str, Any]] = []
    for record in records[last_user_pos + 1 :]:
        record_type = record.get("type")
        is_daemon_hint = False
        is_collab_hint = False
        planner_duration_hint: float | None = None
        if record_type == RECORD_PLANNER and isinstance(record.get("tool_calls"), list):
            pending_cmd_daemon_flags = []
            pending_cmd_collab_flags = []
            planner_timer_durations = []
            pending_batch_calls = []
            has_non_poll_tool = False
            for tc in record["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                tc_is_daemon = _is_daemon_tool_call(tc)
                tc_is_collab = _is_collab_tool_call(tc)
                tc_id = str(tc.get("id") or tc.get("call_id") or "").strip()
                if tc_is_daemon and tc_id:
                    daemon_call_ids.add(tc_id)
                if tc_is_collab and tc_id:
                    collab_call_ids.add(tc_id)
                tc_name = str(tc.get("name") or "").strip().lower()
                tc_args = tc.get("arguments")
                if tc_args is None:
                    tc_args = tc.get("args")
                if tc_args is None:
                    tc_args = tc.get("input")
                if tc_id:
                    turn_tool_calls_by_id[tc_id] = (tc_name, tc_args)
                pending_batch_calls.append((tc_id, tc_name, tc_args))
                if tc_name and tc_name not in _BG_POLL_ONLY_TOOLS:
                    has_non_poll_tool = True
                if (
                    "run_command" in tc_name
                    or "schedule" in tc_name
                    or tc_is_daemon
                    or tc_is_collab
                ):
                    pending_cmd_daemon_flags.append(tc_is_daemon)
                    pending_cmd_collab_flags.append(tc_is_collab)
                dur = _extract_planner_timer_duration(tc)
                if dur is not None:
                    planner_timer_durations.append(dur)
            if pending_bg_tasks and has_non_poll_tool:
                post_bg_tool_calls = True
        elif record.get("status") == "RUNNING" and isinstance(record.get("content"), str):
            # 命令/调度转入后台产生 RUNNING 步时，同步消费本批对应的待配调用，防止同批后续同步步错位
            running_call_id = str(
                record.get("tool_call_id") or record.get("call_id") or ""
            ).strip()
            if running_call_id:
                for idx_b, (b_id, _b_name, _b_args) in enumerate(pending_batch_calls):
                    if b_id == running_call_id:
                        pending_batch_calls.pop(idx_b)
                        break
            elif pending_batch_calls:
                popped_running = False
                for idx_b, (_b_id, b_name, _b_args) in enumerate(pending_batch_calls):
                    if _is_cmd_or_ask_tool(b_name) or "schedule" in b_name:
                        pending_batch_calls.pop(idx_b)
                        popped_running = True
                        break
                if not popped_running:
                    pending_batch_calls.pop(0)
            if _BG_TASK_START_RE.search(record["content"]):
                is_daemon_hint = _is_daemon_from_planner_context(
                    record,
                    daemon_call_ids=daemon_call_ids,
                    pending_cmd_daemon_flags=pending_cmd_daemon_flags,
                )
                is_collab_hint = _is_daemon_from_planner_context(
                    record,
                    daemon_call_ids=collab_call_ids,
                    pending_cmd_daemon_flags=pending_cmd_collab_flags,
                )
                if _is_timer_bg_task_start(record["content"]) and planner_timer_durations:
                    planner_duration_hint = planner_timer_durations.pop(0)
        elif record_type not in (
            RECORD_PLANNER,
            RECORD_SYSTEM_MESSAGE,
            RECORD_EPHEMERAL_MESSAGE,
            RECORD_ERROR_MESSAGE,
            RECORD_CONVERSATION_HISTORY,
        ):
            # 同步结束的工具步（非 RUNNING）也消费一个队头标记，避免错位到后续命令
            if pending_cmd_daemon_flags and record_type in ("RUN_COMMAND", "SCHEDULE"):
                pending_cmd_daemon_flags.pop(0)
            if pending_cmd_collab_flags and record_type in ("RUN_COMMAND", "SCHEDULE"):
                pending_cmd_collab_flags.pop(0)
            rec_type_upper = str(record_type or "").strip().upper()
            if pending_bg_tasks and rec_type_upper not in _BG_POLL_ONLY_RECORD_TYPES:
                post_bg_tool_calls = True
            # 提取本轮通过 frago (app )?ask 产出的结构化决策卡（兼容 RUN_COMMAND / TOOL_RESULT / GENERIC 与 truncated_fields 回读）
            rec_call_id = str(
                record.get("tool_call_id") or record.get("call_id") or ""
            ).strip()
            raw_content = record.get("content") if isinstance(record.get("content"), str) else ""
            rec_tool_name = str(
                record.get("tool_name") or record.get("name") or ""
            ).strip().lower()
            has_cmd_signature = (
                rec_type_upper == "RUN_COMMAND"
                or record.get("exit_code") is not None
                or bool(_cmd_exit_line_re.search(raw_content))
            )
            paired_call: tuple[str, Any] | None = None
            if rec_call_id and rec_call_id in turn_tool_calls_by_id:
                paired_call = turn_tool_calls_by_id[rec_call_id]
                for idx_b, (b_id, _b_name, _b_args) in enumerate(pending_batch_calls):
                    if b_id == rec_call_id:
                        pending_batch_calls.pop(idx_b)
                        break
            elif rec_type_upper in ("RUN_COMMAND", "TOOL_RESULT", "GENERIC"):
                if rec_tool_name:
                    for idx_b, (_b_id, b_name, b_args) in enumerate(pending_batch_calls):
                        if b_name == rec_tool_name:
                            pending_batch_calls.pop(idx_b)
                            paired_call = (b_name, b_args)
                            break
                    if paired_call is None and isinstance(record.get("command"), str):
                        paired_call = (rec_tool_name, record.get("command"))
                if paired_call is None and has_cmd_signature:
                    for idx_b, (_b_id, b_name, b_args) in enumerate(pending_batch_calls):
                        if _is_cmd_or_ask_tool(b_name):
                            pending_batch_calls.pop(idx_b)
                            paired_call = (b_name, b_args)
                            break
                if paired_call is None and pending_batch_calls and rec_type_upper in ("TOOL_RESULT", "GENERIC"):
                    _b_id, b_name, b_args = pending_batch_calls.pop(0)
                    paired_call = (b_name, b_args)
                if paired_call is None and isinstance(record.get("command"), str):
                    paired_call = (rec_tool_name or "run_command", record.get("command"))
            if paired_call is not None:
                p_name, p_args = paired_call
                rec_st_upper = str(record.get("status") or "").strip().upper()
                rec_exit_code = record.get("exit_code")
                exit_code_err = (
                    isinstance(rec_exit_code, int)
                    and not isinstance(rec_exit_code, bool)
                    and rec_exit_code != 0
                )
                step_is_err = (
                    rec_st_upper in (STATUS_ERROR, "FAILED", "CANCELED", "CANCELLED")
                    or bool(record.get("is_error"))
                    or exit_code_err
                )
                if not step_is_err and is_frago_ask_command(p_name, p_args):
                    raw_out = raw_content
                    trunc = record.get("truncated_fields")
                    is_trunc = isinstance(trunc, list) and "content" in trunc
                    if is_trunc:
                        full_out = _read_full_step_content(
                            conversation_id, record.get("step_index")
                        )
                        if full_out:
                            raw_out = full_out
                    exit_m = _cmd_exit_line_re.search(raw_out)
                    if not (exit_m and int(exit_m.group(1)) != 0):
                        card_detail = extract_tool_decision_card_if_valid(
                            p_name, p_args, raw_out, is_error=False
                        )
                        if card_detail is not None:
                            turn_tool_cards.append(card_detail)

        before_pending = set(pending_bg_tasks)
        before_timers = set(pending_timers)
        saw_running_heartbeat = _update_pending_bg_tasks(
            record,
            pending_bg_tasks,
            pending_timers=pending_timers,
            cron_task_ids=cron_task_ids,
            daemon_task_ids=daemon_task_ids,
            is_daemon_hint=is_daemon_hint,
        )
        added_bg = pending_bg_tasks - before_pending
        if added_bg:
            post_bg_tool_calls = False
            raw_content = record.get("content") if isinstance(record.get("content"), str) else ""
            for tid in added_bg:
                if is_collab_hint or _is_collab_bg_task_start(record, raw_content, tid):
                    pending_collab_ids.add(tid)
        removed_bg = before_pending - pending_bg_tasks
        if removed_bg:
            for tid in removed_bg:
                pending_collab_ids.discard(tid)
        if not pending_bg_tasks:
            pending_collab_ids.clear()
            post_bg_tool_calls = False
        added_timers = pending_timers - before_timers
        if added_timers:
            raw_content = record.get("content") if isinstance(record.get("content"), str) else ""
            start_ts = _extract_record_created_ts(record, raw_content)
            dur_s = _parse_timer_duration_seconds(
                raw_content,
                planner_duration_s=planner_duration_hint,
            )
            deadline = (
                (start_ts + dur_s + timer_grace_s)
                if (start_ts is not None and dur_s is not None)
                else None
            )
            for tid in added_timers:
                pending_timer_deadlines[tid] = deadline
        removed_timers = before_timers - pending_timers
        for tid in removed_timers:
            pending_timer_deadlines.pop(tid, None)
        if (
            saw_running_heartbeat
            or (before_pending - pending_bg_tasks)
            or (before_timers - pending_timers)
        ):
            # 收到运行中心跳提醒或有后台任务/Timer 刚完结/取消/到期/作废/中止：
            # 此前为了等待而留下的过渡播报作废，等待后续真正的收尾回复。
            final_text = None
            terminal_error = None
            canceled = False
        rec_status = str(record.get("status") or "").strip().upper()
        if record_type == RECORD_PLANNER and rec_status in STATUS_CANCELED_SET:
            # 思考/生成中途被取消或中断（如 PLANNER_RESPONSE status=CANCELED）：
            # 直接标记结构化取消终态，禁止落入未完成态进而被外层终端正则误判 needs_input。
            final_text = None
            canceled = True
            raw_err = record.get("error")
            terminal_error = (
                str(raw_err).strip()
                if isinstance(raw_err, str) and str(raw_err).strip()
                else TURN_CANCELED_MESSAGE
            )
        elif record_type == RECORD_PLANNER and record.get("tool_calls"):
            # 模型继续发起新一拍工具调用：早先的文字回复只是中间播报。
            final_text = None
            terminal_error = None
            canceled = False
        elif record_type == RECORD_ERROR_MESSAGE and record.get("source") == "SYSTEM":
            # 系统级错误帧（如 401 UNAUTHENTICATED / unexpected EOF / stream interrupted）：
            # 先废掉此前可能落盘的半截回复并记录错误文本；若后续 agy 自动续写（追加
            # EPHEMERAL_MESSAGE 或新的 PLANNER_RESPONSE），则在后续帧中清掉 terminal_error。
            final_text = None
            canceled = False
            raw_err = record.get("error") or record.get("content")
            terminal_error = (
                str(raw_err).strip()
                if isinstance(raw_err, str) and str(raw_err).strip()
                else "AGY system error (ERROR_MESSAGE)"
            )
        elif record_type in (RECORD_ERROR_MESSAGE, RECORD_EPHEMERAL_MESSAGE) or (
            rec_status == STATUS_ERROR
        ):
            # 流式断连报错（ERROR_MESSAGE）或新一拍模型调用启动前的 PreInvocation 注入
            # （EPHEMERAL_MESSAGE）出现在回复之后：说明方才那条无 tool_calls 的
            # PLANNER_RESPONSE 只是断流残片或中间播报，本轮尚未真正收尾。
            final_text = None
            terminal_error = None
            canceled = False
        elif _is_final_model_turn(record):
            final_text = _model_text(record)
            terminal_error = None
            canceled = False
        elif record_type not in (RECORD_CONVERSATION_HISTORY, RECORD_SYSTEM_MESSAGE):
            terminal_error = None
            canceled = False
    # 一次性 Timer 到期自动核销（#134）：超过「创建时间 + 定时时长 + 宽限」仍无终态通知的
    # 孤儿 Timer 自动移出 pending_timers，避免会话已答完后仍白等 10 分钟或 6 小时。
    next_timer_expiry: float | None = None
    if pending_timers:
        now_ts = time.time()
        expired_timers: list[str] = []
        future_deadlines: list[float] = []
        for tid in list(pending_timers):
            deadline = pending_timer_deadlines.get(tid)
            if deadline is not None:
                if now_ts >= deadline:
                    expired_timers.append(tid)
                else:
                    future_deadlines.append(deadline)
        for tid in expired_timers:
            pending_timers.discard(tid)
            pending_timer_deadlines.pop(tid, None)
        if future_deadlines:
            next_timer_expiry = min(future_deadlines)

    cards_tuple = tuple(turn_tool_cards)
    marker = str(last_user_step) if last_user_step is not None else None
    if canceled:
        result = AgyTurn(
            turn_id=marker,
            done=True,
            text="",
            error=terminal_error or TURN_CANCELED_MESSAGE,
            pending_bg_tasks=False,
            canceled=True,
            turn_outcome="canceled",
            tool_decision_cards=cards_tuple,
        )
    else:
        has_pending = bool(pending_bg_tasks or pending_timers)
        if final_text is None or has_pending:
            result = AgyTurn(
                turn_id=marker,
                done=False,
                text=final_text or "",
                error=terminal_error,
                pending_bg_tasks=has_pending,
                canceled=False,
                turn_outcome="error" if terminal_error else "running",
                pending_bg_task_ids=tuple(sorted(pending_bg_tasks)),
                pending_bg_has_collab=bool(pending_bg_tasks & pending_collab_ids),
                has_pending_timers=bool(pending_timers),
                post_bg_tool_calls=bool(post_bg_tool_calls and pending_bg_tasks),
                tool_decision_cards=cards_tuple,
            )
        else:
            result = AgyTurn(
                turn_id=marker,
                done=True,
                text=final_text,
                error=None,
                pending_bg_tasks=False,
                canceled=False,
                turn_outcome="completed",
                tool_decision_cards=cards_tuple,
            )
    if not degraded_from_full:
        _latest_turn_cache_put(cache_key, stat_sig, next_timer_expiry, result)
    return result


# ── 模型名 ──────────────────────────────────────────────────────────
#: 内置子代理档位说明段（``flash_lite`` / ``flash`` / ``pro`` 映射到候选模型名，如将
#: ``flash`` 映射到 ``gemini-4-hydrogen-tiered-high``）。在扫描会话库二进制块提取整场
#: 会话模型前先剥离该说明段，防止把子代理候选档位误判为当前会话模型。
_SUBAGENT_TIER_BLOCK_RE = re.compile(
    rb"flash_lite[\s\S]{0,400}?pro[\x00-\x40()*'\"\n\r\t:=>\-]{1,32}(?:claude|gemini|gpt|o[0-9])[a-z0-9.\-]*"
    rb"|(?<![a-z0-9_\-])(?:flash_lite|flash|pro)[\x00-\x20()*'\"\n\r\t:=>\-]{1,16}(?:claude|gemini|gpt|o[0-9])[a-z0-9.\-]*"
)

#: 模型 slug 的形状：兼容带档位后缀（如 ``claude-sonnet-5-5-medium``、
#: ``gemini-4-argon-medium``、``gemini-3.5-pro-high``）与 ``gen_metadata`` 主生成记录中
#: 不带档位后缀的模型名（如 ``gemini-4-argon``、``gemini-4-hydrogen``）。
#:
#: 前后加词边界断言，且要求要么收在档位词（``low|medium|high|xhigh|max``）上，要么具备
#: 厂商前缀 + 版本号 + 模型家族词尾，从而将 ``used_non_gemini_model``、
#: ``disable-teamwork-forced-flash-model``、``model_enum``、``gemini-3.8-flash-n`` 等近邻
#: 全部挡在外面。
_MODEL_SLUG_RE = re.compile(
    rb"(?<![a-z0-9.\-_])"
    rb"(?:"
    rb"(?:claude|gemini|gpt|o[0-9])[a-z0-9.\-]*-(?:low|medium|high|xhigh|max)"
    rb"|(?:claude|gemini|gpt)-[a-z0-9.\-]*[0-9][a-z0-9.\-]*-(?:argon(?:-d)?|hydrogen|carbon|pro|flash|lite|thinking|sonnet|opus|haiku|mini|nano|turbo|[0-9]+)"
    rb")"
    rb"(?![a-z0-9.\-_])"
)


def session_model(conversation_id: str) -> str | None:
    """从会话库 ``conversations/<id>.db`` 提取这场会话的模型兜底名；读不到时 None。

    新近版本的 ``transcript.jsonl`` 已在每条 ``PLANNER_RESPONSE`` 上直接记录 ``model``
    字段（由 :mod:`frago.session.adapters.agy_records` 优先读取）；本函数作为旧会话或
    缺省行内 ``model`` 字段时的 ``.db`` 兜底读取层。

    只做一件事——把 ``gen_metadata`` / ``executor_metadata`` 的前几块二进制当字节流扫一遍，
    先剔除内置子代理档位说明段，再抠出主模型 slug。读不到（库不在、表是空的、agy 换了格式）
    一律返回 None。
    """
    path = conversation_db_path(conversation_id)
    cache_key = str(path)
    try:
        st = path.stat()
    except OSError:
        with _poll_cache_lock:
            _SESSION_MODEL_CACHE.pop(cache_key, None)
        return None
    wal_mtime_ns = 0
    wal_size = 0
    try:
        wal_st = Path(f"{path}-wal").stat()
        wal_mtime_ns = int(wal_st.st_mtime_ns)
        wal_size = int(wal_st.st_size)
    except OSError:
        pass
    stat_sig = (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino), wal_mtime_ns, wal_size)
    hit, cached_model = _cache_get(_SESSION_MODEL_CACHE, cache_key, stat_sig)
    if hit:
        return cached_model
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        logger.debug("agy conversation db open failed for %s: %s", conversation_id, exc)
        return None
    found_model: str | None = None
    try:
        # ``gen_metadata`` 是每一次模型调用的生成元数据，``executor_metadata`` 是执行器
        # 那份。先问前者（它一定带 slug），前者空再退到后者。
        for table in ("gen_metadata", "executor_metadata"):
            try:
                rows = conn.execute(f"SELECT data FROM {table} ORDER BY idx LIMIT 4").fetchall()
            except sqlite3.Error:
                continue
            for (blob,) in rows:
                if not isinstance(blob, bytes | bytearray):
                    continue
                cleaned = _SUBAGENT_TIER_BLOCK_RE.sub(b" ", bytes(blob))
                found = _MODEL_SLUG_RE.search(cleaned)
                if found is not None:
                    found_model = found.group(0).decode("ascii", errors="replace")
                    break
            if found_model is not None:
                break
    finally:
        conn.close()
    _cache_put(_SESSION_MODEL_CACHE, cache_key, stat_sig, found_model)
    return found_model


# ── 会话元数据与认领 ────────────────────────────────────────────────
@dataclass(frozen=True)
class AgyConversation:
    """一场 agy 会话的门面信息（来自摘要库，不读内容）。"""

    conversation_id: str
    title: str
    """模型给这场会话起的名字。绝大多数会话没有，是空串。"""
    preview: str
    """agy 自己存的一句提要，多半就是开口那句。空会话时也是空串。"""
    workspace: str
    last_modified: float
    """最后修改时刻（epoch 秒）。认领与排序都拿它当判据。"""
    last_user_input: float
    """最后一条用户输入的时刻（epoch 秒）。上面那个为零时拿它兜底。"""
    step_count: int
    parent_conversation_id: str = ""
    """原生子代理的父会话编号（老版本缺列或普通主会话为空串）。"""
    nesting_depth: int = 0
    """原生子代理嵌套层级（普通主会话为 0，>0 表示原生派生子代理）。"""
    agent_name: str = ""
    """原生子代理/工作流代理名（如 'self'、'research'；普通主会话为空串）。"""

    @property
    def is_native_subagent(self) -> bool:
        """三元组联合判定是否为 agy 原生子代理或工作流子会话。"""
        return bool(
            (self.parent_conversation_id or "").strip()
            or int(self.nesting_depth or 0) > 0
            or (self.agent_name or "").strip()
        )


def _summaries_select_exprs(conn: sqlite3.Connection) -> str:
    """根据摘要库实际列集合生成兼容老版本的 SELECT 字段列表（缺列平稳降级）。"""
    try:
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            if r and len(r) > 1
        }
    except sqlite3.Error:
        cols = set()
    parent_expr = "parent_conversation_id" if "parent_conversation_id" in cols else "''"
    depth_expr = "nesting_depth" if "nesting_depth" in cols else "0"
    agent_expr = "agent_name" if "agent_name" in cols else "''"
    return (
        "conversation_id, title, preview, workspace_uris, last_modified_time,"
        f" last_user_input_time, step_count, {parent_expr}, {depth_expr}, {agent_expr}"
    )


def _open_summaries() -> sqlite3.Connection | None:
    """只读打开摘要库。不存在 / 打不开时返回 None，NEVER 抛。

    ``mode=ro`` 且不建 WAL：agy 自己正开着这个库，读的一侧只借一眼元数据，
    不该因为一次读取去动它的写前日志。
    """
    path = summaries_db_path()
    if not path.exists():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        logger.debug("agy summaries db open failed: %s", exc)
        return None


def _parse_modified(raw: Any) -> float:
    """摘要库里的时刻是文本（``YYYY-MM-DD HH:MM:SS.ffffff+00:00``）。"""
    if not isinstance(raw, str) or not raw:
        return 0.0
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return 0.0


def _parse_timestamp(raw: Any) -> datetime | None:
    """转录行上的时刻（``2026-10-13T11:42:52Z``）→ ``datetime``。解不出来时 None。

    ``Z`` 后缀 CANNOT 直接喂 ``fromisoformat``（3.10 及以前不认），要换成正偏移再解；
    与 codex 那一侧同一个写法，两家的时间戳因此落进同一个口径。
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _workspace_of(raw: Any) -> str:
    """``workspace_uris`` 是一段 JSON 数组，形如 ``["file:///Users/alice"]`` 或
    Windows 下的 ``["file:///C:/Users/11744"]``。

    取第一个经统一跨平台 URI 解析转为本机路径（含 URL 解码与 Windows 盘符前导斜杠剥离）；
    非 URI 字符串也会剥掉可能残留的 ``/C:/...`` 前导斜杠。
    """
    if not isinstance(raw, str) or not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return ""
    if not isinstance(parsed, list) or not parsed:
        return ""
    first = parsed[0]
    if not isinstance(first, str):
        return ""
    return strip_windows_drive_leading_slash(file_uri_to_path(first))


def list_conversations(
    limit: int | None = None,
    *,
    include_native_subagents: bool = False,
) -> list[AgyConversation]:
    """列出本机的 agy 会话，最新在上。读不到时返回空列表。

    排序按最后修改时刻。摘要库里的行是 agy 自己维护的，本模块只读不改。
    默认排除 agy 原生子代理/工作流会话（``is_native_subagent`` 为真），保留
    ``include_native_subagents=True`` 供排障显式开启。
    当新会话首轮连续密集调工具、``conversation_summaries.db`` 尚未写入这一行，但
    ``agy-sessions.json`` 已完成认领且 ``brain/<id>/.../transcript.jsonl`` 已落盘时，
    按绑定的目录与转录修改时刻补入清单，避免新会话在摘要库滞后期的 60~95 秒内从左栏和备份隐身。
    """
    conn = _open_summaries()
    rows: list[Any] = []
    if conn is not None:
        try:
            select_cols = _summaries_select_exprs(conn)
            rows = conn.execute(
                f"SELECT {select_cols}"  # noqa: S608
                " FROM conversation_summaries ORDER BY last_modified_time DESC"
            ).fetchall()
        except sqlite3.Error as exc:
            logger.debug("agy summaries query failed: %s", exc)
            rows = []
        finally:
            conn.close()
    bindings_snapshot = _load_bindings()
    bound_dir_by_cid: dict[str, str] = {}
    for entry in bindings_snapshot.values():
        cid_b = entry.get("agy_conversation_id")
        dir_b = entry.get("directory")
        if (
            isinstance(cid_b, str)
            and cid_b
            and cid_b not in bound_dir_by_cid
            and isinstance(dir_b, str)
            and dir_b.strip()
        ):
            bound_dir_by_cid[cid_b] = strip_windows_drive_leading_slash(dir_b.strip())

    raw_convs = [
        AgyConversation(
            conversation_id=str(row[0]),
            title=str(row[1] or ""),
            preview=str(row[2] or ""),
            workspace=_workspace_of(row[3]) or bound_dir_by_cid.get(str(row[0]), ""),
            last_modified=_parse_modified(row[4]),
            last_user_input=_parse_modified(row[5]),
            step_count=int(row[6] or 0),
            parent_conversation_id=str(row[7] or "") if len(row) > 7 else "",
            nesting_depth=int(row[8] or 0) if len(row) > 8 else 0,
            agent_name=str(row[9] or "") if len(row) > 9 else "",
        )
        for row in rows
        if row and row[0]
    ]
    native_subagent_ids = {c.conversation_id for c in raw_convs if c.is_native_subagent}
    out = (
        list(raw_convs)
        if include_native_subagents
        else [c for c in raw_convs if not c.is_native_subagent]
    )
    seen_ids = {conv.conversation_id for conv in out}
    for entry in bindings_snapshot.values():
        cid = entry.get("agy_conversation_id")
        if not isinstance(cid, str) or not cid or cid in seen_ids:
            continue
        if not include_native_subagents and cid in native_subagent_ids:
            continue
        t_path = display_transcript_path(cid)
        try:
            st_mtime = t_path.stat().st_mtime
        except OSError:
            continue
        directory = entry.get("directory")
        out.append(
            AgyConversation(
                conversation_id=cid,
                title="",
                preview="",
                workspace=directory.strip() if isinstance(directory, str) else "",
                last_modified=st_mtime,
                last_user_input=st_mtime,
                step_count=0,
            )
        )
        seen_ids.add(cid)
    out.sort(key=lambda c: c.last_modified, reverse=True)
    return out[:limit] if limit is not None else out


def list_conversations_by_ids(conversation_ids: Collection[str]) -> list[AgyConversation]:
    """按给定 conversation_id 集合精准查询 agy 会话（只读，等价于 list_conversations 的子集）。"""
    ids = [cid for cid in dict.fromkeys(conversation_ids) if isinstance(cid, str) and cid]
    if not ids:
        return []
    ids_set = set(ids)
    conn = _open_summaries()
    rows: list[Any] = []
    if conn is not None:
        try:
            select_cols = _summaries_select_exprs(conn)
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"SELECT {select_cols}"  # noqa: S608
                        f" FROM conversation_summaries WHERE conversation_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
        except sqlite3.Error as exc:
            logger.debug("agy summaries query by ids failed: %s", exc)
            rows = []
        finally:
            conn.close()
    bindings_snapshot = _load_bindings()
    bound_dir_by_cid: dict[str, str] = {}
    for entry in bindings_snapshot.values():
        cid_b = entry.get("agy_conversation_id")
        dir_b = entry.get("directory")
        if (
            isinstance(cid_b, str)
            and cid_b
            and cid_b not in bound_dir_by_cid
            and isinstance(dir_b, str)
            and dir_b.strip()
        ):
            bound_dir_by_cid[cid_b] = strip_windows_drive_leading_slash(dir_b.strip())

    out = [
        AgyConversation(
            conversation_id=str(row[0]),
            title=str(row[1] or ""),
            preview=str(row[2] or ""),
            workspace=_workspace_of(row[3]) or bound_dir_by_cid.get(str(row[0]), ""),
            last_modified=_parse_modified(row[4]),
            last_user_input=_parse_modified(row[5]),
            step_count=int(row[6] or 0),
            parent_conversation_id=str(row[7] or "") if len(row) > 7 else "",
            nesting_depth=int(row[8] or 0) if len(row) > 8 else 0,
            agent_name=str(row[9] or "") if len(row) > 9 else "",
        )
        for row in rows
        if row and row[0]
    ]
    seen_ids = {conv.conversation_id for conv in out}
    for entry in bindings_snapshot.values():
        cid = entry.get("agy_conversation_id")
        if not isinstance(cid, str) or not cid or cid not in ids_set or cid in seen_ids:
            continue
        t_path = display_transcript_path(cid)
        try:
            st_mtime = t_path.stat().st_mtime
        except OSError:
            continue
        directory = entry.get("directory")
        out.append(
            AgyConversation(
                conversation_id=cid,
                title="",
                preview="",
                workspace=directory.strip() if isinstance(directory, str) else "",
                last_modified=st_mtime,
                last_user_input=st_mtime,
                step_count=0,
            )
        )
        seen_ids.add(cid)
    out.sort(key=lambda c: c.last_modified, reverse=True)
    return out


def _load_last_conversations_map() -> dict[str, str]:
    """读取 ``cache/last_conversations.json``，返回 ``{workspace: conversation_id}``。"""
    path = last_conversations_path()
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        key: value
        for key, value in parsed.items()
        if isinstance(key, str) and key and isinstance(value, str) and value
    }


def _last_conversation_for(directory: str) -> str | None:
    """``cache/last_conversations.json`` 里这个目录对应的会话编号。

    键是 agy 自己记下的目录原值，可能带软链接差异，故两侧都比一次。
    """
    parsed = _load_last_conversations_map()
    for key in (directory, normalize_directory(directory)):
        value = parsed.get(key)
        if value:
            return value
    return None


def bound_session_ids() -> set[str]:
    """映射表里已经认出去的 agy 会话编号。

    认领时拿它排除：一个编号只属于一个 frago 会话。两场会话把同一个编号各认一遍，
    等于把两场对话的记录接到一起。
    """
    out: set[str] = set()
    for entry in _load_bindings().values():
        value = entry.get("agy_conversation_id")
        if isinstance(value, str) and value:
            out.add(value)
    return out


def _squeeze(text: str) -> str:
    """去掉全部空白字符，抹平输入框折行与段落缩进差异。"""
    return "".join(text.split())


def _first_user_input_from_transcript(path: Path) -> tuple[float | None, str]:
    """从转录文件开头读取首条 ``USER_INPUT`` 的创建时刻（epoch 秒）与原始 ``content``。

    首条用户输入恒在开头几行，只读头部最多 64KB 即可，不扫整份大文件。
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(64 * 1024).decode("utf-8", errors="replace")
    except OSError:
        return None, ""
    for raw_line in head.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("type") == RECORD_USER_INPUT:
            dt = _parse_timestamp(rec.get("created_at"))
            ts = dt.timestamp() if dt is not None else None
            content = rec.get("content")
            return ts, (content if isinstance(content, str) else "")
    return None, ""


def _recent_history_entries(since_s: float) -> list[tuple[str, str]]:
    """读取 ``history.jsonl`` 尾部在 ``since_s`` 之后提交的 ``(workspace, squeezed_text)``。"""
    path = history_path()
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > 64 * 1024:
                fh.seek(size - 64 * 1024)
                chunk = fh.read()
                _, _, chunk = chunk.partition(b"\n")
            else:
                chunk = fh.read()
        lines = chunk.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[tuple[str, str]] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(rec, dict):
            continue
        dt = _parse_timestamp(rec.get("timestamp"))
        if dt is not None and dt.timestamp() + 1.0 < since_s:
            continue
        workspace = rec.get("workspace")
        text = rec.get("text")
        if isinstance(workspace, str) and isinstance(text, str) and text.strip():
            entries.append((workspace, _squeeze(text)))
    return entries


_SPOOL_HANDLE_RE = re.compile(
    r"(?:employee|skill|prompt)-([A-Za-z0-9_-]{6,})-\d+-\d+\.md"
)


def _ws_in_candidates(workspace: str, candidates: set[str]) -> bool:
    if not workspace:
        return False
    return workspace in candidates or normalize_directory(workspace) in candidates


def _history_entry_matches_tail(entry_text: str, squeezed_tail: str) -> bool:
    """判断单条压缩后的 history 文本是否与 ``squeezed_tail`` 匹配。

    避免 1~2 字符短历史（如 ``ok`` / ``y``）经反向包含误命中任意长提示词。
    """
    if not entry_text or not squeezed_tail:
        return False
    if squeezed_tail in entry_text or entry_text == squeezed_tail:
        return True
    tail_slice = entry_text[-32:]
    return len(tail_slice) >= 8 and tail_slice in squeezed_tail


def _history_workspace_status(
    candidates: set[str],
    since_s: float,
    squeezed_tail: str,
    *,
    entries: list[tuple[str, str]] | None = None,
) -> Literal["none", "target_only", "other_only", "ambiguous"]:
    """核对 ``history.jsonl`` 中命中 ``squeezed_tail`` 的记录归属目录分布。

    - ``other_only``：仅落在其他目录，明确与目标目录冲突；
    - ``ambiguous``：目标目录与其他目录均有同尾缀输入，未确认目录归属的会话不可凭尾缀认领；
    - ``target_only``：仅在目标目录出现；
    - ``none``：历史记录中无命中。
    """
    recent = _recent_history_entries(since_s) if entries is None else entries
    if not recent:
        return "none"
    matched_workspaces = [
        ws for ws, text in recent if _history_entry_matches_tail(text, squeezed_tail)
    ]
    if not matched_workspaces:
        return "none"
    in_target = any(_ws_in_candidates(ws, candidates) for ws in matched_workspaces)
    in_other = any(not _ws_in_candidates(ws, candidates) for ws in matched_workspaces)
    if in_other and not in_target:
        return "other_only"
    if in_other and in_target:
        return "ambiguous"
    return "target_only"


def _history_contradicts_workspace(
    candidates: set[str], since_s: float, squeezed_tail: str
) -> bool:
    """若 ``history.jsonl`` 存在且记下了含 ``squeezed_tail`` 的近期输入，核对是否全落在别的目录。"""
    return _history_workspace_status(candidates, since_s, squeezed_tail) == "other_only"


def _embedded_spool_handles(content: str) -> set[str]:
    """提取 ``USER_INPUT`` 正文中嵌入的 frago 提示词载体把手集合。"""
    if not content:
        return set()
    return set(_SPOOL_HANDLE_RE.findall(content))


def _content_contradicts_claim(
    first_content: str,
    *,
    safe_handle: str,
    squeezed_tail: str,
) -> bool:
    """判断候选会话的首条 ``USER_INPUT`` 是否与本次认领线索明确矛盾。"""
    if not first_content:
        return False
    if len(safe_handle) >= 6:
        embedded = _embedded_spool_handles(first_content)
        if embedded and safe_handle not in embedded:
            return True
    return bool(squeezed_tail and squeezed_tail not in _squeeze(first_content))


def _iter_fresh_unclaimed_transcripts(
    since_s: float,
    taken: set[str],
    conversations: dict[str, AgyConversation],
    matches_workspace: Any,
    *,
    last_conv_by_cid: dict[str, set[str]] | None = None,
    candidates: set[str] | None = None,
) -> list[tuple[float, str, str]]:
    """枚举 ``brain/`` 下未认领、修改时刻不早于 ``since_s`` 且首条用户输入不早于 ``since_s`` 的转录。

    返回 ``[(moment, conversation_id, first_user_content), ...]``，按 ``moment`` 升序。
    ``transcript.jsonl`` 的 ``created_at`` 精确到整秒（无毫秒小数），而 ``since_ms`` 含毫秒，
    故时刻比较统一留 1 秒整秒截断余量（``+ 1.0 >= since_s``）。
    """
    root = brain_root()
    if not root.is_dir():
        return []
    fresh: list[tuple[float, str, str]] = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    for dentry in entries:
        if not dentry.is_dir():
            continue
        cid = dentry.name
        if cid in taken:
            continue
        conv = conversations.get(cid)
        if conv is not None:
            if conv.workspace and not matches_workspace(conv):
                continue
            # 已在摘要库里且最后修改早于本次启动锚点超过 60s 的历史旧会话，跳过逐目录 stat()
            if conv.last_modified > 0 and conv.last_modified + 60.0 < since_s:
                continue
        if (
            (conv is None or not conv.workspace)
            and last_conv_by_cid
            and candidates
            and cid in last_conv_by_cid
            and not (last_conv_by_cid[cid] & candidates)
        ):
            continue
        t_path = display_transcript_path(cid)
        try:
            st = t_path.stat()
        except OSError:
            continue
        if st.st_mtime + 1.0 < since_s:
            continue
        first_ts, first_content = _first_user_input_from_transcript(t_path)
        if first_ts is not None and first_ts + 1.0 < since_s:
            continue
        moment = first_ts if first_ts is not None else st.st_mtime
        fresh.append((moment, cid, first_content))
    fresh.sort(key=lambda item: (item[0], item[1]))
    return fresh


def find_transcript_by_handle(
    handle: str,
    *,
    since_ms: int | None = None,
    directory: str | None = None,
) -> str | None:
    """纯只读把手转录探活：不加写锁、不扫摘要全表，检查盘上是否已有含精确把手的原生转录落地。

    供新建会话强杀前活体闸门（Liveness Guard）及快速认领探测使用：
    - 若 ``handle`` 已在 ``agy-sessions.json`` 存在绑定且对应转录非空，直接 O(1) 返回；
    - 否则按 ``since_ms`` 时间剪枝扫描 ``brain/`` 近期活跃目录，仅打开极少数新建转录核对首条
      ``USER_INPUT`` 是否精确携带本 ``handle`` 载体标识；
    - 全程零副作用、不抛异常，未命中或存在歧义返回 None。
    """
    raw_handle = str(handle or "").strip()
    if not raw_handle:
        return None
    safe_handle = "".join(c if (c.isalnum() or c in "_-") else "_" for c in raw_handle)
    if len(safe_handle) < 6:
        return None

    with contextlib.suppress(Exception):
        existing = get_binding(raw_handle)
        if existing:
            t_existing = display_transcript_path(existing)
            if t_existing.is_file() and t_existing.stat().st_size > 0:
                return existing

    root = brain_root()
    if not root.is_dir():
        return None

    since_s = (since_ms / 1000.0) if since_ms is not None else 0.0
    try:
        entries = list(os.scandir(root))
    except OSError:
        return None

    hits: list[tuple[float, str]] = []
    for dentry in entries:
        if not dentry.is_dir():
            continue
        cid = dentry.name
        t_path = display_transcript_path(cid)
        try:
            st = t_path.stat()
        except OSError:
            continue
        if st.st_size <= 0:
            continue
        if since_s > 0 and st.st_mtime + 1.0 < since_s:
            continue
        first_ts, first_content = _first_user_input_from_transcript(t_path)
        if not first_content:
            continue
        if since_s > 0 and first_ts is not None and first_ts + 1.0 < since_s:
            continue
        embedded = _embedded_spool_handles(first_content)
        if embedded:
            if safe_handle not in embedded:
                continue
        elif safe_handle not in first_content:
            continue
        moment = first_ts if first_ts is not None else st.st_mtime
        hits.append((moment, cid))

    if not hits:
        return None

    hit_ids = [cid for _moment, cid in hits]
    convs_by_id: dict[str, AgyConversation] = {}
    with contextlib.suppress(Exception):
        convs_by_id = {c.conversation_id: c for c in list_conversations_by_ids(hit_ids)}

    candidates = (
        {directory, normalize_directory(directory)}
        if directory and directory.strip()
        else None
    )
    filtered: list[tuple[float, str]] = []
    for moment, cid in hits:
        conv = convs_by_id.get(cid)
        if conv is not None:
            if conv.is_native_subagent:
                continue
            if candidates and conv.workspace and not _ws_in_candidates(conv.workspace, candidates):
                continue
        filtered.append((moment, cid))

    if len(filtered) == 1:
        return filtered[0][1]
    return None


def claim_conversation(
    directory: str,
    since_ms: int,
    *,
    prompt_tail: str | None = None,
    handle: str | None = None,
    exclude_ids: set[str] | frozenset[str] | None = None,
) -> str | None:
    """认领会话编号：取工作目录匹配、在 ``since_ms`` 之后动过、且还没被认过的那个。

    四个来源依次试（所有路径均强制工作目录一致性校验与线索矛盾过滤，严禁跨目录抢绑）：

    1. **实时转录精确因果认领**（``brain/<id>/.system_generated/logs/transcript.jsonl``）——
       若调用方给出了本次把手 ``handle``（落在载体文件路径中）或提示词尾段 ``prompt_tail``，
       先核验工作目录归属与 ``history.jsonl`` 跨目录歧义，再与新转录首条用户输入比对。
    2. ``cache/last_conversations.json`` —— 目录最近一场会话线索。须核对目录归属与首条输入
       不与本次 ``handle`` / ``prompt_tail`` 矛盾。
    3. 摘要库按时刻筛 —— 工作目录匹配、最后修改晚于锚点、未被认过且不与线索矛盾；
       同目录并发多候选且携带 ``handle`` 时禁止盲猜。
    4. ``history.jsonl`` + 新转录兜底 —— 仅在调用方未提供 ``prompt_tail`` 且摘要库滞后时启用，
       须确保尾缀非跨目录歧义且候选唯一。

    找不到返回 None，NEVER 抛。
    """
    # 极速命中：若该 handle 已由 SessionStart 钩子或前序轮询绑定，且不在排除集合中、
    # 且不是原生子代理，直接 O(1) 返回，免去锁内全库扫描 2400+ 会话与目录。
    if handle:
        already = get_binding(handle)
        if already and (not exclude_ids or already not in exclude_ids):
            found = list_conversations_by_ids([already])
            if not any(c.conversation_id == already and c.is_native_subagent for c in found):
                return already

    all_conversations = {
        c.conversation_id: c for c in list_conversations(include_native_subagents=True)
    }
    native_subagent_ids = {
        cid for cid, conv in all_conversations.items() if conv.is_native_subagent
    }
    conversations = {
        cid: conv for cid, conv in all_conversations.items() if cid not in native_subagent_ids
    }

    if handle:
        already = get_binding(handle)
        if (
            already
            and already not in native_subagent_ids
            and (not exclude_ids or already not in exclude_ids)
        ):
            return already

    candidates = {directory, normalize_directory(directory)}
    since_s = since_ms / 1000.0
    taken = set(bound_session_ids()) | native_subagent_ids
    if exclude_ids:
        taken.update(s.strip() for s in exclude_ids if isinstance(s, str) and s.strip())

    def _matches(conv: AgyConversation) -> bool:
        return _ws_in_candidates(conv.workspace, candidates)

    last_conv_by_cid: dict[str, set[str]] = {}
    for ws, mapped_cid in _load_last_conversations_map().items():
        last_conv_by_cid.setdefault(mapped_cid, set()).update({ws, normalize_directory(ws)})

    def _workspace_verdict(cid: str) -> Literal["match", "mismatch", "unknown"]:
        conv = conversations.get(cid)
        if conv is not None and conv.workspace:
            return "match" if _matches(conv) else "mismatch"
        ws_set = last_conv_by_cid.get(cid)
        if ws_set:
            return "match" if bool(ws_set & candidates) else "mismatch"
        return "unknown"

    safe_handle = (
        "".join(c if (c.isalnum() or c in "_-") else "_" for c in handle) if handle else ""
    )
    squeezed_tail = _squeeze(prompt_tail or "")
    fresh_transcripts: list[tuple[float, str, str]] | None = None
    recent_history: list[tuple[str, str]] | None = None

    def _get_recent_history() -> list[tuple[str, str]]:
        nonlocal recent_history
        if recent_history is None:
            recent_history = _recent_history_entries(since_s)
        return recent_history

    def _get_fresh_transcripts() -> list[tuple[float, str, str]]:
        nonlocal fresh_transcripts
        if fresh_transcripts is None:
            raw_fresh = _iter_fresh_unclaimed_transcripts(
                since_s, taken, conversations, _matches
            )
            fresh_transcripts = [
                (moment, cid, first_content)
                for moment, cid, first_content in raw_fresh
                if cid not in taken and _workspace_verdict(cid) != "mismatch"
            ]
        return fresh_transcripts

    if (len(safe_handle) >= 6) or squeezed_tail:
        eligible_fresh = _get_fresh_transcripts()
        if len(safe_handle) >= 6:
            handle_hits = [
                cid
                for _moment, cid, first_content in eligible_fresh
                if first_content and safe_handle in first_content
            ]
            if len(handle_hits) == 1:
                return handle_hits[0]
            if len(handle_hits) > 1:
                return None
        if squeezed_tail:
            hist_status = _history_workspace_status(
                candidates, since_s, squeezed_tail, entries=_get_recent_history()
            )
            if hist_status != "other_only":
                require_confirmed_ws = hist_status == "ambiguous"
                tail_hits = [
                    cid
                    for _moment, cid, first_content in eligible_fresh
                    if first_content
                    and squeezed_tail in _squeeze(first_content)
                    and not _content_contradicts_claim(
                        first_content, safe_handle=safe_handle, squeezed_tail=squeezed_tail
                    )
                    and (not require_confirmed_ws or _workspace_verdict(cid) == "match")
                ]
                if len(tail_hits) == 1:
                    return tail_hits[0]
                if len(tail_hits) > 1:
                    return None
        # 同目录并发歧义保护（#123）：存在多个未认领新鲜会话且有 handle 时，
        # 禁止落入启发式盲猜，宁可留待下一拍也不把甲认成乙。
        if handle and len(eligible_fresh) > 1:
            return None

    def _transcript_contradicts(cid: str) -> bool:
        if not squeezed_tail and len(safe_handle) < 6:
            return False
        _ts, content = _first_user_input_from_transcript(display_transcript_path(cid))
        return _content_contradicts_claim(
            content, safe_handle=safe_handle, squeezed_tail=squeezed_tail
        )

    hinted = _last_conversation_for(directory)
    if hinted and hinted not in taken and _workspace_verdict(hinted) != "mismatch":
        conv = conversations.get(hinted)
        if conv is not None:
            if conv.last_modified >= since_s and _matches(conv) and not _transcript_contradicts(
                hinted
            ):
                return hinted
        else:
            t_path = display_transcript_path(hinted)
            try:
                st = t_path.stat()
            except OSError:
                st = None
            if st is not None and st.st_mtime + 1.0 >= since_s:
                first_ts, first_content = _first_user_input_from_transcript(t_path)
                moment = first_ts if first_ts is not None else st.st_mtime
                if moment + 1.0 >= since_s and not _content_contradicts_claim(
                    first_content, safe_handle=safe_handle, squeezed_tail=squeezed_tail
                ):
                    return hinted

    matching_convs: list[tuple[float, str]] = []
    for conv in conversations.values():
        if conv.conversation_id in taken or not _matches(conv):
            continue
        if conv.last_modified < since_s:
            continue
        if _transcript_contradicts(conv.conversation_id):
            continue
        matching_convs.append((conv.last_modified, conv.conversation_id))
    if matching_convs:
        if handle and len(matching_convs) > 1:
            return None
        matching_convs.sort(key=lambda item: (item[0], item[1]))
        return matching_convs[0][1]

    # 调用方已提供精确线索（prompt_tail）但未命中任何候选时，不再退回 history.jsonl
    # 盲捞同目录其他并发会话的历史尾缀（#123）。
    if not squeezed_tail:
        recent = _get_recent_history()
        history_tails = [
            text[-32:]
            for ws, text in recent
            if _ws_in_candidates(ws, candidates) and text
        ]
        if history_tails:
            eligible_fresh = _get_fresh_transcripts()
            history_hits: list[str] = []
            for _moment, cid, first_content in eligible_fresh:
                if not first_content or _content_contradicts_claim(
                    first_content, safe_handle=safe_handle, squeezed_tail=""
                ):
                    continue
                squeezed_content = _squeeze(first_content)
                verdict = _workspace_verdict(cid)
                for ht in history_tails:
                    if ht not in squeezed_content:
                        continue
                    ht_status = _history_workspace_status(
                        candidates, since_s, ht, entries=recent
                    )
                    if ht_status == "other_only":
                        continue
                    if ht_status == "ambiguous" and verdict != "match":
                        continue
                    history_hits.append(cid)
                    break
            if len(history_hits) == 1:
                return history_hits[0]

    return None


def claim_and_bind(
    frago_session_id: str,
    directory: str,
    since_ms: int,
    *,
    prompt_tail: str | None = None,
    exclude_ids: set[str] | frozenset[str] | None = None,
) -> str | None:
    """跨进程+进程内互斥执行「认领 + 落盘绑定」：防止并发会话在各自写绑定前挑中同一个编号（#123）。"""
    from frago.file_guard import locked_file

    with locked_file(_bindings_path(), timeout_s=5.0, exclusive=True), _claim_lock:
        existing = get_binding(frago_session_id)
        if existing is not None:
            return existing
        claimed = claim_conversation(
            directory,
            since_ms,
            prompt_tail=prompt_tail,
            handle=frago_session_id,
            exclude_ids=exclude_ids,
        )
        if not claimed:
            return None
        if not put_binding(frago_session_id, claimed, directory):
            return None
        return claimed


# ── 身份映射 ────────────────────────────────────────────────────────
def _load_bindings() -> dict[str, dict[str, Any]]:
    """读映射文件（带 ``(mtime_ns, size, ino)`` 内存缓存）。不存在 / 损坏一律当"没有绑定"，NEVER 让调用方崩。"""
    path = _bindings_path()
    key = os.path.abspath(path)
    try:
        st = os.stat(path)
    except OSError:
        with _bindings_cache_lock:
            _bindings_cache.pop(key, None)
        return {}
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    with _bindings_cache_lock:
        cached = _bindings_cache.get(key)
        if cached is not None and cached[0] == sig:
            return {k: dict(v) for k, v in cached[1].items()}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        logger.debug("agy bindings file corrupt, treated as empty")
        return {}
    if not isinstance(parsed, dict):
        return {}
    clean = {k: v for k, v in parsed.items() if isinstance(v, dict)}
    with _bindings_cache_lock:
        if len(_bindings_cache) > 16:
            _bindings_cache.clear()
        _bindings_cache[key] = (sig, {k: dict(v) for k, v in clean.items()})
    return clean


def _save_bindings(bindings: dict[str, dict[str, Any]]) -> None:
    """先写临时文件再原子替换，避免半截文件把下次读取带崩。"""
    path = _bindings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(bindings, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    with _bindings_cache_lock:
        _bindings_cache.pop(os.path.abspath(path), None)


def get_binding(frago_session_id: str) -> str | None:
    """取该 frago 会话已认领的 agy 会话编号；没有则 None。"""
    entry = _load_bindings().get(frago_session_id)
    if not entry:
        return None
    value = entry.get("agy_conversation_id")
    return value if isinstance(value, str) and value else None


def bound_directory(conversation_id: str) -> str | None:
    """从身份映射账本反查该 agy 会话认领时记下的工作目录；没有则 None。

    agy 在冷启动 ``--conversation <id>`` 重建轨迹时可能把 ``conversation_summaries.db``
    里的 ``workspace_uris`` 覆写为空串，但 frago 首次认领该会话时已在 ``agy-sessions.json``
    里记下了真实启动目录，据此兜底。
    """
    if not conversation_id:
        return None
    for entry in _load_bindings().values():
        if entry.get("agy_conversation_id") == conversation_id:
            directory = entry.get("directory")
            if isinstance(directory, str) and directory.strip():
                return strip_windows_drive_leading_slash(directory.strip())
    return None


def _is_caller_of_handle(frago_session_id: str, candidate_conversation_id: str) -> bool:
    """判断 candidate_conversation_id 是否正是该启动把手的派发调用方自身。

    认领型内核在并发或环境继承场景下，可能把调用方主会话的 ID 误当成新子会话去绑定。
    命中此检查说明绑定目标就是发起者本人，必须拒绝落盘，避免污染调用方会话出身。
    """
    handle = (frago_session_id or "").strip()
    cid = (candidate_conversation_id or "").strip()
    if not handle or not cid or handle == cid:
        return False
    try:
        from frago.session.session_origin import find_relation

        rel = find_relation(handle)
        if rel is not None and str(rel.get("parent") or "").strip() == cid:
            return True
    except Exception:
        pass
    if handle.startswith("webui-"):
        return False
    try:
        from frago.session.async_dispatch import list_dispatch_jobs

        for job in list_dispatch_jobs(
            target_session_id=handle, active_only=True, _reconcile=False
        ):
            if str(job.caller_session_id or "").strip() == cid:
                return True
    except Exception:
        pass
    return False


def put_binding(frago_session_id: str, conversation_id: str, directory: str) -> bool:
    """写入映射。一旦建立就不再重认（重认会让两场会话的记录互串）。

    若目标 ``conversation_id`` 恰好是该 ``frago_session_id`` 的派发调用方自身，或已被其他
    ``frago_session_id`` 抢先占用，则拒绝写入并返回 ``False``，从源头阻断并发串线（#123）。
    """
    from frago.file_guard import locked_file

    if _is_caller_of_handle(frago_session_id, conversation_id):
        logger.warning(
            "Refusing agy put_binding: conversation_id=%s equals caller of handle=%s",
            conversation_id,
            frago_session_id,
        )
        return False
    with locked_file(_bindings_path(), timeout_s=5.0, exclusive=True), _claim_lock:
        bindings = _load_bindings()
        for other_key, other_entry in bindings.items():
            if other_key != frago_session_id and other_entry.get("agy_conversation_id") == conversation_id:
                logger.warning(
                    "Refusing agy put_binding: conversation_id=%s already bound to %s (requested by %s)",
                    conversation_id,
                    other_key,
                    frago_session_id,
                )
                return False
        bindings[frago_session_id] = {
            "frago_session_id": frago_session_id,
            "agy_conversation_id": conversation_id,
            "directory": normalize_directory(directory),
            "claimed_at": int(time.time() * 1000),
        }
        _save_bindings(bindings)
    if not (frago_session_id or "").startswith("webui-"):
        try:
            from frago.session.async_dispatch import sync_claimed_target_session_id

            sync_claimed_target_session_id(
                frago_session_id,
                conversation_id,
                agent_type="agy",
                cwd=directory,
            )
        except Exception:
            logger.debug(
                "sync_claimed_target_session_id failed for %s -> %s",
                frago_session_id,
                conversation_id,
                exc_info=True,
            )
    # 仅当当前进程本身已加载服务端路由模块时才失效进程内缓存，
    # 绝不在短命 CLI / agy-hook 子进程里冷导入整个 FastAPI 后端（曾白白耗时 1.5–2.5s）。
    workbench_routes = sys.modules.get("frago.server.routes.workbench")
    if workbench_routes is not None:
        with contextlib.suppress(Exception):
            workbench_routes._invalidate_session_rows_cache()
    return True


def drop_binding(frago_session_id: str) -> None:
    """清掉映射（如续接一场已被用户删掉的 agy 会话）。"""
    from frago.file_guard import locked_file

    with locked_file(_bindings_path(), timeout_s=5.0, exclusive=True), _claim_lock:
        bindings = _load_bindings()
        if bindings.pop(frago_session_id, None) is None:
            return
        _save_bindings(bindings)


def drop_bindings_pointing_at(conversation_id: str) -> list[str]:
    """清掉所有指向这场 agy 会话的映射，回被清掉的 frago 会话编号。

    与 codex / opencode 同一条规矩：映射的键是 frago 侧的编号、值是 agy 侧的编号，
    两边不是同一个编号空间，按值反查并摘除。
    """
    from frago.file_guard import locked_file

    with locked_file(_bindings_path(), timeout_s=5.0, exclusive=True), _claim_lock:
        bindings = _load_bindings()
        dropped = [
            key
            for key, entry in bindings.items()
            if entry.get("agy_conversation_id") == conversation_id
        ]
        if not dropped:
            return []
        for key in dropped:
            del bindings[key]
        _save_bindings(bindings)
        return dropped


# ── 会话删除 ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class DeletedAgySession:
    """删掉一场 agy 会话在本机落盘后的交代。"""

    conversation_id: str
    removed: list[str]
    problems: list[str]


def _write_json_atomic(path: Path, payload: Any) -> None:
    """先写同目录临时文件再原子替换，避免半截 JSON 把 agy 自己的读取带崩。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _prune_last_conversations(conversation_id: str) -> bool:
    """从 ``cache/last_conversations.json`` 里摘掉指着这场会话的目录映射。"""
    path = last_conversations_path()
    if not path.exists():
        return False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    keys = [k for k, v in parsed.items() if v == conversation_id]
    if not keys:
        return False
    for k in keys:
        del parsed[k]
    _write_json_atomic(path, parsed)
    return True


def _prune_conversation_metadata(conversation_id: str) -> bool:
    """从 ``cache/conversation_metadata.json`` 里摘掉这场会话的缓存条目。"""
    path = conversation_metadata_path()
    if not path.exists():
        return False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    convs = parsed.get("conversations")
    if not isinstance(convs, dict) or conversation_id not in convs:
        return False
    del convs[conversation_id]
    _write_json_atomic(path, parsed)
    return True


def _is_presence_locked(lock_file: Path) -> bool:
    """检测 ``presence/<id>.lock`` 是否正被活着的 agy 进程持有排他锁。

    本机实测：活着的 agy 进程全程在 ``presence/<id>.lock`` 上持 ``flock`` 排他锁，进程退出后
    0 字节锁文件仍留在盘上但不再持锁。删除前用非阻塞 ``LOCK_EX | LOCK_NB`` 试探一次：拿不到锁
    说明这场会话此刻正有 agy 进程在跑（哪怕不是由 frago 的 tmux 起的），绝不能在它写库时硬删。
    """
    if not lock_file.exists():
        return False
    try:
        import fcntl
    except ImportError:
        return False
    try:
        with lock_file.open("r") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def delete_session_files(conversation_id: str) -> DeletedAgySession | None:
    """全量清理一场 agy 会话在 ``~/.gemini/antigravity-cli/`` 下的落盘数据。

    agy 没有原生删除子命令，但它的落盘边界按会话编号天然隔离：

    1. ``conversation_summaries.db`` 的单表 ``conversation_summaries``（无外键、无触发器）
       ——WebUI 左栏与 ``agy`` 列表都读它，先删这一行；
    2. ``brain/<id>/`` —— 转录 ``transcript.jsonl`` 与工件目录，家族判定与会话详情读它；
    3. ``conversations/<id>.db``（含 ``-wal`` / ``-shm``）—— 单场独立的步骤 protobuf 库；
    4. ``annotations/<id>.pbtxt`` 与 ``presence/<id>.lock`` —— 标题注解与锁文件；
    5. ``cache/last_conversations.json`` 与 ``cache/conversation_metadata.json`` 里的对应键值。

    动手前先探 ``presence/<id>.lock`` 上有没有活着的 agy 进程持锁：有就抛 ``OSError``，一个文件
    都不动。**绝不碰 ``~/.frago/sessions/agy/`` 下的备份副本**，那份归 ``frago session search``
    检索用。本机已经没有任何该会话落盘时返回 None，由调用方转成 404。
    """
    cid = conversation_id.strip()
    if not cid:
        return None

    bdir = brain_dir(cid)
    db_file = conversation_db_path(cid)
    ann_file = annotation_path(cid)
    lock_file = presence_lock_path(cid)
    sum_db = summaries_db_path()

    if _is_presence_locked(lock_file):
        raise OSError(f"这场 agy 会话还在运行（{lock_file.name} 被占用），先结束运行再删")

    in_summaries = False
    if sum_db.exists():
        try:
            conn = sqlite3.connect(str(sum_db), timeout=5.0)
            try:
                row = conn.execute(
                    "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                    (cid,),
                ).fetchone()
                in_summaries = row is not None
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise OSError(f"摘要库打不开：{exc}") from exc

    has_files = bdir.is_dir() or db_file.exists() or ann_file.exists() or lock_file.exists()
    if not in_summaries and not has_files:
        return None

    removed: list[str] = []
    problems: list[str] = []

    if in_summaries:
        try:
            conn = sqlite3.connect(str(sum_db), timeout=5.0)
            try:
                conn.execute(
                    "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                    (cid,),
                )
                conn.commit()
            finally:
                conn.close()
            removed.append(f"摘要库记录 {sum_db}")
        except sqlite3.Error as exc:
            raise OSError(f"摘要库记录没删掉：{exc}") from exc

    if bdir.is_dir() and bdir.name == cid:
        try:
            shutil.rmtree(bdir)
            removed.append(f"会话目录 {bdir}")
        except OSError as exc:
            if not removed:
                raise
            problems.append(f"会话目录没删掉：{exc}")

    if db_file.exists() or Path(f"{db_file}-wal").exists() or Path(f"{db_file}-shm").exists():
        db_err: OSError | None = None
        for target in (db_file, Path(f"{db_file}-wal"), Path(f"{db_file}-shm")):
            if not target.exists():
                continue
            try:
                target.unlink()
            except OSError as exc:
                db_err = exc
        if db_err is not None:
            if not removed:
                raise db_err
            problems.append(f"会话库没删掉：{db_err}")
        else:
            removed.append(f"会话库 {db_file}")

    if ann_file.exists():
        try:
            ann_file.unlink()
            removed.append(f"会话注解 {ann_file}")
        except OSError as exc:
            problems.append(f"会话注解没删掉：{exc}")

    if lock_file.exists():
        try:
            lock_file.unlink()
            removed.append(f"在线锁 {lock_file}")
        except OSError as exc:
            problems.append(f"在线锁没删掉：{exc}")

    try:
        if _prune_last_conversations(cid):
            removed.append(f"目录最近会话映射 {last_conversations_path()}")
    except OSError as exc:
        problems.append(f"目录最近会话映射没摘掉：{exc}")

    try:
        if _prune_conversation_metadata(cid):
            removed.append(f"元数据缓存 {conversation_metadata_path()}")
    except OSError as exc:
        problems.append(f"元数据缓存没摘掉：{exc}")

    return DeletedAgySession(conversation_id=cid, removed=removed, problems=problems)
