"""会话记录的统一入口（spec 20260729-session-workbench-webui Phase 1）。

服务层只跟这个模块打交道：要清单叫 :func:`list_sessions`，要记录叫
:func:`read_records`，要原文叫 :func:`read_raw`。哪一家、怎么翻，全在这一层里判完，
上面不需要知道 Claude Code 的记录躺在 JSONL 里而 opencode 的在 SQLite 里。

哪一家的翻译层由 :mod:`frago.session.adapters` 的注册表给出，这里不写 if/else——以后
再接第三个 CLI，只要它登记进注册表，这个模块一个字不用改。

分层：核心数据层，NEVER import ``server/`` 或 ``cli/``。
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any

from frago.session import (
    adapters,
    agy_store,
    codex_store,
    coreagent_store,
    opencode_store,
    session_index,
    session_origin,
)
from frago.session.adapters import claude_code_records
from frago.session.adapters.agy_records import translate_session as translate_agy_session
from frago.session.session_index import SessionStatus, TailSignals, derive_status
from frago.session.session_origin import OriginIndex, SessionOrigin, SessionRelation
from frago.session.unified_record import RecordFamily, UnifiedRecord

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "DeletedSession",
    "SessionCard",
    "SessionDeleteUnsupported",
    "SessionFilesMissing",
    "UnknownSessionFamily",
    "clear_family_cache",
    "delete_session",
    "detect_family",
    "get_session_directory",
    "list_sessions",
    "list_sessions_for_ids",
    "locate_session_file",
    "read_raw",
    "read_records",
    "sort_key",
    "transcript_fingerprint",
]

# 分页是硬要求，不是礼貌。单条工具结果见过 7.2 万字符、单条用户消息见过 22 万字符，
# 一次拉整场大会话会把浏览器打死。
DEFAULT_LIMIT = 200
MAX_LIMIT = 500

# opencode 的会话编号一律带这个前缀（``ses_058288655ffeYMxYC1AZKCcv56``），
# 消息与片段则是 ``msg_`` / ``prt_``。
_OPENCODE_SESSION_PREFIX = "ses_"

# Claude Code 的会话编号是文件名里的 UUID（``00a02979-7eb4-5c70-94ae-867c8281e3f6``）。
_UUID_SHAPE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class UnknownSessionFamily(ValueError):
    """这个会话编号两家的形状都不像。服务层据此回 404，NEVER 猜一家试试。"""


@dataclass
class SessionCard:
    """左栏清单里的一条会话。两家的会话行各自映射成这个形状后合并排序。"""

    session_id: str
    family: RecordFamily
    title: str
    directory: str
    created_at: int
    """毫秒时间戳。"""

    last_active_at: int
    """毫秒时间戳。会话文件最后被动过的时刻，判"还在跑吗"用它。"""

    last_reply_at: int | None = None
    """最后一句 agent 回复是什么时候说的（毫秒时间戳）。

    与上一格分开是因为两者会差很远：hook 每拦一次工具、模型每改一次标题都会推进"最后
    动过"，但那些都不是任何人说了话。它只用来显示与判「今天动过没」，**不参与清单
    排序**——排序按创建时刻，见 :func:`sort_key`。"""

    agent_paths: list[str] = field(default_factory=list)
    """这场会话下出现过的子 agent 轨迹。主会话一条也没有时是 ``[]``。"""

    status: SessionStatus = "idle"
    """四档之一。判定顺序见 :func:`~frago.session.session_index.derive_status`。"""

    digest_done: str | None = None
    """最近一件确定做完的事：末尾最近那条 agent 回复的头一行。没有就留空。"""

    digest_stuck: str | None = None
    """当前阻塞点：状态为报错时那条报错的消息。其余情况恒为空。"""

    origin: SessionOrigin = "human"
    """这场是人自己开的，还是 frago 派出去干活的 worker。判据见
    :mod:`frago.session.session_origin`；判不出来一律算人开的。"""

    parent_session_id: str | None = None
    """派活的那场会话。只有认得出来的 worker 才有值；人开的会话恒为空。

    左栏据此把 worker 折到派活的那一场下面。认不出父亲的 worker 仍是 worker，
    只是没地方可挂——界面另有一处收它们，NEVER 在这里编一个父亲出来。

    分支会话（人从原会话圈一段原文分出来的那种）也有值：它算人开的，但同样折到原会话
    下面。"""

    relation: SessionRelation | None = None
    """这场会话作为子会话的那层关系：种类（派活 / 分支 / 交接）与收口没有。不是任何会话的
    子会话时为空。判据见 :mod:`frago.session.session_origin`「关系种类」。"""

    last_kind: str | None = None
    """末条实质记录的形态（如 tool.call / user.say / agent.say）。"""

    employee_id: str | None = None
    """由员工岗位入口发起时对应的岗位编号（如 ``stock``）；普通会话为 ``None``。"""

    lifecycle_state: str | None = None
    """本体五态生命周期（queued | running | awaiting_input | completed | error | cancelled）。"""


_FAMILY_CACHE_CAPACITY = 512
# 键：(session_id, codex_root, coreagent_root, agy_root) -> family
# 仅缓存明确探盘命中的 codex / coreagent / agy，不对未命中的 claude-code 退路做负缓存，
# 避免新会话刚落盘前被先查一次后误判；带上三家根目录（纯内存路径计算，零 I/O）以隔离单测环境。
_family_cache: OrderedDict[tuple[str, str, str, str], RecordFamily] = OrderedDict()
_family_cache_lock = Lock()


def clear_family_cache() -> None:
    """清空 UUID 家族查找缓存。"""
    with _family_cache_lock:
        _family_cache.clear()


def _family_cache_key(sid: str) -> tuple[str, str, str, str]:
    return (
        sid,
        str(codex_store.sessions_root()),
        str(coreagent_store.sessions_root()),
        str(agy_store.brain_root()),
    )


def _family_cache_get(key: tuple[str, str, str, str]) -> RecordFamily | None:
    with _family_cache_lock:
        family = _family_cache.get(key)
        if family is None:
            return None
        _family_cache.move_to_end(key)
        return family


def _family_cache_put(key: tuple[str, str, str, str], family: RecordFamily) -> None:
    with _family_cache_lock:
        _family_cache[key] = family
        _family_cache.move_to_end(key)
        while len(_family_cache) > _FAMILY_CACHE_CAPACITY:
            _family_cache.popitem(last=False)


def detect_family(session_id: str) -> RecordFamily:
    """判出这个会话编号属于哪一家。

    opencode 靠形状就能分出来：它的编号一律带 ``ses_`` 前缀，而 UUID 的字符集不含下划线，
    两套编号规则天生撞不上。

    **Claude Code、codex、CoreAgent、agy 四家分不开。** codex 的会话编号也是 UUID 形状
    （``01a01a98-82e9-7013-b24e-e5e91b03995a`` 是 UUIDv7），agy 的会话编号同样是裸 UUID，
    三家的编号空间与 Claude Code 的整个重叠。CoreAgent 的编号本来自带 ``core_`` 前缀，
    但那是**发号那一侧**的约定，拦不住编号由调用方原样递进内核的用法：内核照着给的编号
    落盘，前缀就没了。本机实测有三场这样的会话，记录躺在 CoreAgent 的目录下，编号却是裸
    UUID。所以形状像 UUID 时不能只看形状：先去 codex 的 rollout 目录、再去 CoreAgent 的
    记录目录、再去 agy 的 brain 目录各看一眼有没有这场会话，都没有才当 Claude Code。

    次序是"先查 codex、再查 CoreAgent、再查 agy、都查不到才退回 Claude Code"，不是反过来：
    Claude Code 是历史默认，把它放在退路上，另外三家没装 / 没有这场会话时行为与从前
    一模一样。这一眼的代价是三次探盘，各家的根目录不存在时各自立刻返回；明确命中的
    ``codex`` / ``coreagent`` / ``agy`` UUID 会进入有界 LRU 家族缓存，未命中的
    ``claude-code`` 退路不做负缓存，避免新会话刚落盘被误判。

    形状都不像时抛 :class:`UnknownSessionFamily`，NEVER 默认当成 Claude Code——
    默认一家会让别家的编号被拿去翻 JSONL，翻出空的，看起来像会话没记录。
    """
    sid = session_id.strip()
    if not sid:
        raise UnknownSessionFamily(f"会话编号 {session_id!r} 不属于已知的任何一家")
    if sid.startswith(_OPENCODE_SESSION_PREFIX):
        return "opencode"
    if sid.startswith(coreagent_store.SESSION_ID_PREFIX):
        return "coreagent"
    if _UUID_SHAPE.match(sid):
        cache_key = _family_cache_key(sid)
        cached = _family_cache_get(cache_key)
        if cached is not None:
            return cached
        if _is_codex_session(sid):
            _family_cache_put(cache_key, "codex")
            return "codex"
        if _is_coreagent_session(sid):
            _family_cache_put(cache_key, "coreagent")
            return "coreagent"
        if _is_agy_session(sid):
            _family_cache_put(cache_key, "agy")
            return "agy"
        return "claude-code"
    if _is_coreagent_session(sid):
        return "coreagent"
    raise UnknownSessionFamily(f"会话编号 {session_id!r} 不属于已知的任何一家")


def locate_session_file(session_id: str) -> Path | None:
    """按家族定位会话的原始记录文件。找不到返回 None，NEVER 抛。

    单一事实源出口：通过内核会话适配器注册表（get_kernel_session_adapter）统一收口，
    杜绝上层服务私设旁路分支与末端 if/else 穷举。
    """
    try:
        family = detect_family(session_id)
    except UnknownSessionFamily:
        return None

    try:
        adapter = adapters.get_kernel_session_adapter(family)
        return adapter.locate_transcript(session_id)
    except Exception:
        return None


_JSONL_CWD_HEAD_LINES = 128


def _jsonl_head_cwd(path: Path) -> str | None:
    """从 JSONL 会话文件头部提取 ``cwd``，最多只扫前若干行以维持 O(1) 上界。"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= _JSONL_CWD_HEAD_LINES:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict):
                    cwd = record.get("cwd")
                    if isinstance(cwd, str) and cwd.strip():
                        return cwd.strip()
    except OSError:
        return None
    return None


def _path_fingerprint(path: Path | None) -> tuple[str, int, int, int | None] | None:
    """单个落盘文件的实时变更指纹 ``(path, st_mtime_ns, st_size, st_ino)``。"""
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size, getattr(st, "st_ino", None))


def get_session_directory(session_id: str) -> str | None:
    """O(1) 单场工作目录定位：优先读取本体唯一真源 ``cwd``，缺省再按家族单场直查。

    彻底取代通过 :func:`list_sessions` 全量扫盘寻找单场目录的做法：
    1. 优先查 :func:`frago.session.service.get_default_session_service`（本体单场 O(1) 字典查找）。
    2. 本体未登记或 ``cwd`` 为空时，按家族直读单场数据源（opencode SQLite 单行 / codex rollout 首行 /
       agy 摘要库单行 / Claude Code 或 CoreAgent JSONL 头部 ``cwd``），不调用 ``list_sessions()``。
    """
    sid = session_id.strip()
    if not sid:
        return None

    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        rec = get_default_session_service().get_session(sid)
        if rec is not None and isinstance(rec.cwd, str) and rec.cwd.strip():
            return rec.cwd.strip()

    try:
        family = detect_family(sid)
    except UnknownSessionFamily:
        return None

    try:
        if family == "opencode":
            return opencode_store.session_directory(sid)
        if family == "codex":
            meta = codex_store.session_meta(sid)
            if meta is not None and meta.cwd.strip():
                return meta.cwd.strip()
            return codex_store.bound_directory(sid)
        if family == "agy":
            return agy_store.session_directory(sid)
        if family == "coreagent":
            path = coreagent_store.find_session_file(sid)
            return _jsonl_head_cwd(path) if path is not None else None
        path = claude_code_records.find_session_file(sid)
        return _jsonl_head_cwd(path) if path is not None else None
    except Exception:
        return None


def transcript_fingerprint(session_id: str) -> Any | None:
    """返回单场会话转录/数据库的实时变更指纹；无真实落盘载体或未知家族时返回 None。

    各家覆盖：
    - ``opencode``: 单场会话与消息/片段的 SQLite 实时指纹（兼容 WAL 模式）。
    - ``agy``: ``transcript.jsonl`` 与 ``transcript_full.jsonl`` 两份文件的 stat 指纹。
    - ``codex``: 对应 rollout JSONL 的 stat 指纹。
    - ``coreagent`` / ``claude-code``: 对应 JSONL 文件的 stat 指纹。
    """
    sid = session_id.strip()
    if not sid:
        return None
    try:
        family = detect_family(sid)
    except UnknownSessionFamily:
        return None

    try:
        if family == "opencode":
            fp = opencode_store.session_fingerprint(sid)
            return ("opencode", fp) if fp is not None else None
        if family == "agy":
            sig_main = _path_fingerprint(agy_store.transcript_path(sid))
            sig_full = _path_fingerprint(agy_store.full_transcript_path(sid))
            if sig_main is None and sig_full is None:
                return None
            return ("agy", sig_main, sig_full)
        if family == "codex":
            sig = _path_fingerprint(codex_store.find_rollout(sid))
            return ("codex", sig) if sig is not None else None
        if family == "coreagent":
            sig = _path_fingerprint(coreagent_store.find_session_file(sid))
            return ("coreagent", sig) if sig is not None else None
        sig = _path_fingerprint(claude_code_records.find_session_file(sid))
        return ("claude-code", sig) if sig is not None else None
    except Exception:
        return None


def _is_codex_session(session_id: str) -> bool:
    """codex 那边有没有这场会话。查不动一律当"没有"，NEVER 因此让判定失败。"""
    try:
        if not codex_store.sessions_root().is_dir():
            return False
        return codex_store.find_rollout(session_id) is not None
    except Exception:  # noqa: BLE001 — 判家族 NEVER 因为一次读盘失败而炸
        return False


def _is_coreagent_session(session_id: str) -> bool:
    """CoreAgent 那边有没有这场会话。查不动一律当"没有"，NEVER 因此让判定失败。

    只对**不带前缀**的编号有意义：带 ``core_`` 的在形状那一步就归了家。这一眼存在的理由
    是编号前缀拦不住直接起内核的用法，见 :func:`detect_family`。
    """
    try:
        if not coreagent_store.sessions_root().is_dir():
            return False
        return coreagent_store.session_exists(session_id)
    except Exception:  # noqa: BLE001 — 判家族 NEVER 因为一次读盘失败而炸
        return False


def _is_agy_session(session_id: str) -> bool:
    """agy 那边有没有这场会话。查不动一律当"没有"，NEVER 因此让判定失败。

    判据走 :func:`agy_store.has_conversation`（目录整个不在时回 False，转录、brain 目录、
    会话库或摘要库行任一在时回 True），而不是 :func:`agy_store.conversation_exists`
    ——后者在 brain 目录整个读不到时返回 True（那是给认领用的：读不到不等于会话没了），
    拿来判家族会把每一个认不出的裸 UUID 都归给 agy。这里要的恰好是反过来：**看不见就当
    不是**，最坏结果是退回 Claude Code，与接 agy 之前的行为一模一样。
    """
    try:
        return agy_store.has_conversation(session_id)
    except Exception:  # noqa: BLE001 — 判家族 NEVER 因为一次读盘失败而炸
        return False


def _ms(seconds: float | None) -> int | None:
    """秒 → 毫秒。``scan_sessions()`` 用的是 epoch 秒（浮点），统一记录一律毫秒整数。

    这里只做数值换算，不落 ``datetime``，因此不触碰项目的 naive local time 约定。
    """
    return None if seconds is None else int(seconds * 1000)


def _digests(status: SessionStatus, tail: TailSignals) -> tuple[str | None, str | None]:
    """摘要两格：已完成、卡在。

    **「要你做」那一格不做，留空。** 判不出来——会话停在等人输入时，末条记录就是 agent
    的回复，与已经答完在数据上一模一样。硬凑一格出来会把所有正常结束的会话都标成在等你。

    「卡在」只在状态为报错时给：那句话的出处就是那条报错记录。状态不是报错却挂一句"卡在
    某处"，等于凭空断言一件没有出处的事。
    """
    return tail.digest_done, (tail.error_message if status == "error" else None)


def _cards_from_claude_rows(
    rows: Collection[session_index.SessionSummary],
    origins: OriginIndex,
    liveness: Mapping[str, bool] | None = None,
) -> list[SessionCard]:
    cards: list[SessionCard] = []
    # "还在跑吗"取决于现在几点，所以这一步在每次列会话时算，NEVER 连同索引一起缓存。
    # 全清单共用同一个 ``now``，免得同一份数据里前后两张卡按不同的当下判定。
    now = time.time()
    for row in rows:
        sid = row.sid
        if not sid:
            continue
        last_active = _ms(row.last_active_ts) or 0
        created = _ms(row.first_ts)
        alive = liveness.get(sid) if liveness is not None else None
        status = derive_status(row.tail.last_kind, row.last_active_ts, now, alive=alive)
        digest_done, digest_stuck = _digests(status, row.tail)
        title = (
            row.custom_title
            or row.ai_title
            or row.slug
            # 开口第一句在清单里只露头 100 字，与 ``scan_sessions()`` 的 preview 同口径。
            or (row.first_user or "")[:100]
            or sid
        )
        cards.append(
            SessionCard(
                session_id=sid,
                family="claude-code",
                title=str(title),
                directory=str(row.cwd or ""),
                created_at=created if created is not None else last_active,
                last_active_at=last_active,
                last_reply_at=_ms(row.tail.last_reply_ts),
                # 子 agent 轨迹要翻完整场会话才数得出来，本机 1127 个文件全翻一遍是分钟
                # 量级。清单这一层不给，展开某一场时由记录本身的 ``agent_path`` 表达。
                agent_paths=[],
                status=status,
                digest_done=digest_done,
                digest_stuck=digest_stuck,
                origin=origins.origin_of(sid),
                parent_session_id=origins.parent_of(sid),
                relation=origins.relation_of(sid),
                last_kind=row.tail.last_kind,
                employee_id=row.employee_id,
            )
        )
    return cards


def _claude_cards(
    origins: OriginIndex, liveness: Mapping[str, bool] | None = None
) -> list[SessionCard]:
    """Claude Code 那一侧的会话卡片。

    标题按「人定的 > 模型起的 > CLI 分配的 > 开口第一句 > 会话编号」依次退让，取到
    第一个非空的就停。全空时用会话编号，NEVER 留空串——左栏一行没有字，人点不动它。

    字段来自 :mod:`frago.session.session_index`，不走 ``scan_sessions()``。后者为了凑齐
    清单要的这几样会把 2.7 GB 里每一行 JSON 都解析一遍，7 秒出头；而它同时还在服务
    ``/api/claude-sessions`` 背后那个 React 页面，那条路上的行为一个字都不能动。所以这里
    另起一条路径，两边各读各的。
    """
    return _cards_from_claude_rows(
        session_index.list_session_summaries(),
        origins,
        liveness=liveness,
    )


def _cards_from_coreagent_rows(
    rows: Collection[session_index.SessionSummary],
    origins: OriginIndex,
    liveness: Mapping[str, bool] | None = None,
) -> list[SessionCard]:
    now = time.time()
    cards: list[SessionCard] = []
    for row in rows:
        sid = row.sid
        if not sid:
            continue
        last_active = _ms(row.last_active_ts) or 0
        created = _ms(row.first_ts)
        alive = liveness.get(sid) if liveness is not None else None
        status = derive_status(row.tail.last_kind, row.last_active_ts, now, alive=alive)
        digest_done, digest_stuck = _digests(status, row.tail)
        cards.append(
            SessionCard(
                session_id=sid,
                family="coreagent",
                title=row.ai_title or (row.first_user or "")[:100] or sid,
                directory=str(row.cwd or ""),
                created_at=created if created is not None else last_active,
                last_active_at=last_active,
                last_reply_at=_ms(row.tail.last_reply_ts),
                agent_paths=[],
                status=status,
                digest_done=digest_done,
                digest_stuck=digest_stuck,
                origin=origins.origin_of(sid),
                parent_session_id=origins.parent_of(sid),
                relation=origins.relation_of(sid),
                last_kind=row.tail.last_kind,
                employee_id=row.employee_id,
            )
        )
    return cards


def _coreagent_cards(
    origins: OriginIndex, liveness: Mapping[str, bool] | None = None
) -> list[SessionCard]:
    """CoreAgent 那一侧的会话卡片。

    字段全部走 Claude Code 那条路径——记录的形状就是那一套，只是根目录换成 CoreAgent
    自己的，索引也另存一份（两侧的文件混在同一份缓存里，删掉一侧会连带另一侧重算）。

    **标题先认发起方给的名字，再退回开口第一句。** 起 CoreAgent 的人可以在启动时命名
    （``frago-core --title``），名字写在记录里，与 Claude Code 给会话命名用的是同一种行。
    定时任务、待办拟稿这些由程序发起的会话都有名字——它们的开口第一句是一整段说明书，
    二十场摆在左栏长得一模一样。没有名字时才用开口第一句：那正是人交给它的那句任务。
    两样都没有时用会话编号，NEVER 留空串——左栏一行没有字，人点不动它。
    """
    return _cards_from_coreagent_rows(
        session_index.list_session_summaries(
            coreagent_store.sessions_root(), session_index.COREAGENT_CACHE_FILE
        ),
        origins,
        liveness=liveness,
    )


def _cards_from_opencode_rows(
    rows: list[opencode_store.OpencodeSessionRow],
    tails: Mapping[str, TailSignals],
    origins: OriginIndex,
    liveness: Mapping[str, bool] | None = None,
) -> list[SessionCard]:
    now = time.time()
    cards: list[SessionCard] = []
    for row in rows:
        tail = tails.get(row.session_id, TailSignals())
        # 这一家的时刻是毫秒，判"还在跑吗"要换回秒——两家的口径必须一致，否则 opencode
        # 那侧会因为数值大了一千倍而永远判成刚刚活动过。
        alive = liveness.get(row.session_id) if liveness is not None else None
        status = derive_status(tail.last_kind, row.time_updated / 1000, now, alive=alive)
        digest_done, digest_stuck = _digests(status, tail)
        _, clean_title = session_index.split_employee_block(row.title or "")
        cards.append(
            SessionCard(
                session_id=row.session_id,
                family="opencode",
                title=clean_title or row.session_id,
                directory=row.directory,
                created_at=row.time_created,
                last_active_at=row.time_updated,
                last_reply_at=_ms(tail.last_reply_ts),
                agent_paths=[],
                status=status,
                digest_done=digest_done,
                digest_stuck=digest_stuck,
                origin=origins.origin_of(row.session_id),
                parent_session_id=origins.parent_of(row.session_id),
                relation=origins.relation_of(row.session_id),
                last_kind=tail.last_kind,
                employee_id=tail.employee_id,
            )
        )
    return cards


def _opencode_cards(
    origins: OriginIndex, liveness: Mapping[str, bool] | None = None
) -> list[SessionCard]:
    """opencode 那一侧的会话卡片。时刻本来就是毫秒，直接照抄。

    状态与摘要跟 Claude Code 那侧共用同一套判据（``session_index``），只是这一家的失效
    判据是会话行的 ``time_updated`` 而不是文件大小加修改时刻。
    """
    rows = opencode_store.list_sessions()
    tails = session_index.opencode_tail_signals(rows)
    return _cards_from_opencode_rows(rows, tails, origins, liveness=liveness)


def _cards_from_codex_rows(
    metas: list[codex_store.RolloutMeta],
    entries: Mapping[str, session_index.CodexIndexEntry],
    origins: OriginIndex,
    liveness: Mapping[str, bool] | None = None,
) -> list[SessionCard]:
    now = time.time()
    cards: list[SessionCard] = []
    for meta in metas:
        entry = entries.get(meta.session_id)
        tail = entry.tail if entry is not None else TailSignals()
        alive = liveness.get(meta.session_id) if liveness is not None else None
        status = derive_status(tail.last_kind, meta.mtime, now, alive=alive)
        digest_done, digest_stuck = _digests(status, tail)
        last_active = int(meta.mtime * 1000)
        created = (
            int(meta.started_at.timestamp() * 1000) if meta.started_at is not None else last_active
        )
        cards.append(
            SessionCard(
                session_id=meta.session_id,
                family="codex",
                title=(entry.title if entry is not None else None) or meta.session_id,
                directory=meta.cwd,
                created_at=created,
                last_active_at=last_active,
                last_reply_at=_ms(tail.last_reply_ts),
                agent_paths=[],
                status=status,
                digest_done=digest_done,
                digest_stuck=digest_stuck,
                origin=origins.origin_of(meta.session_id),
                parent_session_id=origins.parent_of(meta.session_id),
                relation=origins.relation_of(meta.session_id),
                last_kind=tail.last_kind,
                employee_id=tail.employee_id,
            )
        )
    return cards


def _codex_cards(
    origins: OriginIndex, liveness: Mapping[str, bool] | None = None
) -> list[SessionCard]:
    """codex 那一侧的会话卡片。

    时刻的来源与另外两家不同：codex 不给会话存"最后更新时刻"这种字段，rollout 文件的
    修改时刻就是它。起始时刻取 ``session_meta`` 里的那个，取不到时退回修改时刻，
    NEVER 留 0——那会让这场会话在按时间排的清单里沉到最底下，等于宣布它不存在。

    标题只能取开口第一句：codex 既不让人给会话起名（``codex archive`` 的会话名是另一
    回事，绝大多数会话没有），也不让模型生成标题。第一句都取不到时用会话编号，NEVER
    留空串——左栏一行没有字，人点不动它。
    """
    metas = codex_store.list_sessions()
    entries = session_index.codex_tail_signals(metas)
    return _cards_from_codex_rows(metas, entries, origins, liveness=liveness)


def _agy_moment(
    conv: agy_store.AgyConversation,
    *,
    last_reply_ts: float | None = None,
    transcript_mtime: float | None = None,
    has_transcript_mtime: bool = False,
) -> float | None:
    """取 agy 会话最后活动时刻：综合摘要库、实时转录文件修改时间与最后回复时间取最大值。

    Antigravity 在对话进行中实时追加 ``transcript.jsonl``，但 SQLite 摘要库的
    ``last_modified_time`` 常滞后数分钟甚至数小时；只取摘要库会导致
    ``last_active_at < last_reply_at`` 倒挂，并触发非 tmux 活跃会话误报异常中断。
    调用方若已从 :func:`agy_tail_signals` 透传 ``transcript_mtime``（``has_transcript_mtime=True``），
    直接复用该值，避免对上千场会话重复执行第二遍 ``os.stat()``。
    """
    candidates: list[float] = []
    for candidate in (conv.last_modified, conv.last_user_input):
        if candidate and candidate > 0:
            candidates.append(float(candidate))
    if last_reply_ts is not None and last_reply_ts > 0:
        candidates.append(float(last_reply_ts))
    if has_transcript_mtime:
        if transcript_mtime is not None and transcript_mtime > 0:
            candidates.append(float(transcript_mtime))
    else:
        try:
            t_mtime = agy_store.transcript_path(conv.conversation_id).stat().st_mtime
            if t_mtime > 0:
                candidates.append(float(t_mtime))
        except OSError:
            pass
    return max(candidates) if candidates else None


def _cards_from_agy_convs(
    convs: list[agy_store.AgyConversation],
    entries: Mapping[str, session_index.AgyIndexEntry],
    origins: OriginIndex,
    liveness: Mapping[str, bool] | None = None,
) -> list[SessionCard]:
    now = time.time()
    cards: list[SessionCard] = []
    for conv in convs:
        cid = conv.conversation_id
        entry = entries.get(cid)
        tail = entry.tail if entry is not None else TailSignals()
        moment = _agy_moment(
            conv,
            last_reply_ts=tail.last_reply_ts,
            transcript_mtime=entry.transcript_mtime if entry is not None else None,
            has_transcript_mtime=entry is not None,
        )
        if moment is None:
            logger.debug("agy conversation %s has neither a timestamp nor a transcript", cid)
            continue
        alive = liveness.get(cid) if liveness is not None else None
        status = session_index.derive_status(tail.last_kind, moment, now, alive=alive)
        digest_done, digest_stuck = _digests(status, tail)
        last_active = int(moment * 1000)
        created = (
            entry.created_at
            if entry is not None and entry.created_at is not None and entry.created_at > 0
            else last_active
        )
        first_user = entry.title if entry is not None else None
        _, clean_preview = session_index.split_employee_block(conv.preview or "")
        cards.append(
            SessionCard(
                session_id=cid,
                family="agy",
                title=conv.title or first_user or clean_preview or cid,
                directory=conv.workspace,
                created_at=created,
                last_active_at=last_active,
                last_reply_at=_ms(tail.last_reply_ts),
                # 子 agent 轨迹要翻完整场会话才数得出来，清单这一层各家都不给。
                agent_paths=[],
                status=status,
                digest_done=digest_done,
                digest_stuck=digest_stuck,
                origin=origins.origin_of(cid),
                parent_session_id=origins.parent_of(cid),
                relation=origins.relation_of(cid),
                last_kind=tail.last_kind,
                employee_id=tail.employee_id,
            )
        )
    return cards


def _agy_cards(
    origins: OriginIndex, liveness: Mapping[str, bool] | None = None
) -> list[SessionCard]:
    """agy 那一侧的会话卡片。

    门面那几样（标题、工作目录、时刻）取自 agy 自己的摘要库，**不为了凑清单去翻转录**；
    而状态与摘要要判「末条记录是谁」，这一步非翻转录不可，于是走
    :func:`~frago.session.session_index.agy_tail_signals`（内部按摘要库时刻与转录文件
    大小、修改时刻缓存 :func:`~frago.session.session_index.tail_signals_of` 的结果），
    NEVER 自己再定一套——各家各定一套，同一批会话在左栏与中栏就会各说各话。

    标题按「模型起的 > 摘要库里那句提要 > 会话编号」退让。提要多半就是开口那句，两样都
    没有时用会话编号，NEVER 留空串——左栏一行没有字，人点不动它。

    时刻三处依次退让（见 :func:`_agy_moment`）；三者全为零、转录又不存在时这张卡不摆：
    那是一条空壳会话（agy 连一次输入都没记下），摆出来就是一张时刻为 0 的卡。
    """
    convs = agy_store.list_conversations()
    active_ids = (
        {sid for sid, alive in liveness.items() if alive}
        if liveness is not None
        else None
    )
    entries = session_index.agy_tail_signals(
        convs,
        translate_fn=translate_agy_session,
        active_ids=active_ids,
    )
    return _cards_from_agy_convs(convs, entries, origins, liveness=liveness)


def sort_key(card: SessionCard) -> int:
    """清单按哪个时刻排：**会话创建时刻**，写入后不再变。

    左栏的次序是「这场会话什么时候开的」，不是「最后谁说了话」。按回复时刻排，一场
    正在说话的会话每答一句就往上跳一次，人刚看到的那一行转眼换了位置；For you 也不
    是排序依据，它只是卡片上的一枚标记。
    """
    return card.created_at


def _apply_ontology_alignment(
    cards: list[SessionCard],
    *,
    liveness: Mapping[str, bool] | None = None,
    probes: Any | None = None,
    onto_by_sid: Mapping[str, Any] | None = None,
) -> list[SessionCard]:
    """本体五态消费端对齐：读取 SessionOntologyService 状态并收敛错误/僵尸态，防止读回误折叠。"""
    if not cards:
        return cards
    with contextlib.suppress(Exception):
        from frago.session.service import (
            can_write_ontology_store,
            collect_live_runtime_probes,
            evaluate_session_liveness_and_state,
            get_default_session_service,
        )

        onto_svc = get_default_session_service()
        resolved_onto = (
            onto_by_sid
            if onto_by_sid is not None
            else {rec.session_id: rec for rec in onto_svc.list_sessions() if rec.session_id}
        )
        now_s = time.time()
        live_tmux_ids: set[str] | None = None
        core_alive = getattr(liveness, "_core_alive", None) if liveness is not None else None
        if liveness is not None:
            live_tmux_ids = set(liveness)
        if probes is None:
            probes = collect_live_runtime_probes(
                live_tmux_ids=live_tmux_ids,
                core_alive=core_alive,
                now_s=now_s,
            )
        pending_heals: list[tuple[Any, ...]] = []
        for card in cards:
            rec = resolved_onto.get(card.session_id)
            alive = liveness.get(card.session_id) if liveness is not None else None
            if rec is not None and rec.origin == "channel":
                card.origin = "channel"
            elif rec is not None and rec.origin == "schedule" and card.origin != "worker":
                card.origin = "schedule"
            if not card.employee_id and rec is not None and rec.employee_id:
                card.employee_id = rec.employee_id
            last_reply_s = (
                (card.last_reply_at / 1000.0)
                if isinstance(card.last_reply_at, int | float) and card.last_reply_at > 0
                else None
            )
            ev = evaluate_session_liveness_and_state(
                session_id=card.session_id,
                onto_rec=rec,
                card_status=card.status,
                last_kind=card.last_kind,
                last_active_s=float(card.last_active_at or 0) / 1000.0,
                last_reply_s=last_reply_s,
                digest_stuck=card.digest_stuck,
                in_tmux=bool(alive is True),
                liveness_flag=alive,
                core_alive=core_alive,
                probes=probes,
                now_s=now_s,
                collapse_unmanaged_dead=bool(alive is False),
                has_unanswered_card=None,
            )
            card.status = ev.ui_status  # type: ignore[assignment]
            card.lifecycle_state = ev.lifecycle_state
            if ev.ui_status == "running":
                card.digest_stuck = None
            elif ev.tool_aborted and not card.digest_stuck:
                card.digest_stuck = ev.heal_summary or "process_terminated_mid_turn"
            if ev.heal_target is not None:
                if ev.heal_target == "completed":
                    card.digest_stuck = None
                pending_heals.append(
                    (card.session_id, ev.heal_target, ev.heal_summary, ev.heal_waiting_reason)
                )
        if pending_heals and can_write_ontology_store(onto_svc):
            with contextlib.suppress(Exception):
                onto_svc.store.batch_reconcile_states(pending_heals)
    return cards


def list_sessions(
    liveness: Mapping[str, bool] | None = None,
    *,
    probes: Any | None = None,
    onto_by_sid: Mapping[str, Any] | None = None,
) -> list[SessionCard]:
    """五家的会话合并成一份清单，按创建时刻倒序（见 :func:`sort_key`）。

    一家读不出来（库不存在、目录不存在）不影响其余几家——各家的读取层各自把失败收敛成
    空列表，这里不做二次兜底，也 NEVER 因为一家没数据就整份返回空。

    出身索引（人开的 / frago 派的 worker、以及谁派的）取**一份**给各家共用：各取各的，
    同一批卡片会按两份数据判，界面上就会出现一场会话在这一刻是主干、下一刻是子项。
    """
    origins = session_origin.load_origin_index()
    if liveness is None:
        cards = (
            _claude_cards(origins)
            + _opencode_cards(origins)
            + _codex_cards(origins)
            + _coreagent_cards(origins)
            + _agy_cards(origins)
        )
    else:
        cards = (
            _claude_cards(origins, liveness=liveness)
            + _opencode_cards(origins, liveness=liveness)
            + _codex_cards(origins, liveness=liveness)
            + _coreagent_cards(origins, liveness=liveness)
            + _agy_cards(origins, liveness=liveness)
        )
    # 同刻时按会话编号定序，让同一份数据两次调用的结果一致。
    cards.sort(key=lambda card: (sort_key(card), card.session_id), reverse=True)
    return _apply_ontology_alignment(
        cards,
        liveness=liveness,
        probes=probes,
        onto_by_sid=onto_by_sid,
    )


def list_sessions_for_ids(
    session_ids: Collection[str],
    liveness: Mapping[str, bool] | None = None,
    *,
    probes: Any | None = None,
    hints: session_index.CachedEmployeeHints | None = None,
    origins: OriginIndex | None = None,
    onto_by_sid: Mapping[str, Any] | None = None,
) -> list[SessionCard]:
    """按给定 session_id 集合精准构建五家卡片（读只读缓存，不扫全量文件、不覆盖全量索引）。"""
    ids = [sid for sid in dict.fromkeys(session_ids) if isinstance(sid, str) and sid]
    if not ids:
        return []
    resolved_origins = origins if origins is not None else session_origin.load_origin_index()
    family_hints = hints.family_by_sid if hints is not None else {}

    claude_ids: list[str] = []
    coreagent_ids: list[str] = []
    opencode_ids: list[str] = []
    codex_ids: list[str] = []
    agy_ids: list[str] = []
    unknown_ids: list[str] = []

    for sid in ids:
        fam = family_hints.get(sid)
        if fam is None and onto_by_sid is not None:
            rec = onto_by_sid.get(sid)
            rec_fam = getattr(rec, "family", None) if rec is not None else None
            if isinstance(rec_fam, str) and rec_fam:
                fam = rec_fam
        if fam == "claude-code":
            claude_ids.append(sid)
        elif fam == "coreagent":
            coreagent_ids.append(sid)
        elif fam == "opencode" or sid.startswith(_OPENCODE_SESSION_PREFIX):
            opencode_ids.append(sid)
        elif fam == "codex":
            codex_ids.append(sid)
        elif fam == "agy":
            agy_ids.append(sid)
        else:
            unknown_ids.append(sid)

    if unknown_ids:
        claude_ids.extend(unknown_ids)
        opencode_ids.extend(unknown_ids)
        coreagent_ids.extend(unknown_ids)
        codex_ids.extend(unknown_ids)
        agy_ids.extend(unknown_ids)

    cards: list[SessionCard] = []
    if claude_ids:
        c_rows = session_index.list_session_summaries_for_ids(
            claude_ids,
            path_hints=hints.claude_paths if hints is not None else None,
        )
        cards.extend(_cards_from_claude_rows(c_rows, resolved_origins, liveness=liveness))
    if opencode_ids:
        oc_rows = opencode_store.list_sessions_by_ids(opencode_ids)
        oc_tails = session_index.opencode_tail_signals_for_ids(oc_rows)
        cards.extend(
            _cards_from_opencode_rows(oc_rows, oc_tails, resolved_origins, liveness=liveness)
        )
    if codex_ids:
        cx_metas = codex_store.list_sessions_by_ids(codex_ids)
        cx_entries = session_index.codex_tail_signals_for_ids(cx_metas)
        cards.extend(
            _cards_from_codex_rows(cx_metas, cx_entries, resolved_origins, liveness=liveness)
        )
    if coreagent_ids:
        ca_rows = session_index.list_session_summaries_for_ids(
            coreagent_ids,
            coreagent_store.sessions_root(),
            session_index.COREAGENT_CACHE_FILE,
            path_hints=hints.coreagent_paths if hints is not None else None,
        )
        cards.extend(_cards_from_coreagent_rows(ca_rows, resolved_origins, liveness=liveness))
    if agy_ids:
        ag_convs = agy_store.list_conversations_by_ids(agy_ids)
        ag_entries = session_index.agy_tail_signals_for_ids(
            ag_convs, translate_fn=translate_agy_session
        )
        cards.extend(
            _cards_from_agy_convs(ag_convs, ag_entries, resolved_origins, liveness=liveness)
        )

    if len(cards) > 1 and unknown_ids:
        deduped: list[SessionCard] = []
        seen: set[str] = set()
        for card in cards:
            if card.session_id in seen:
                continue
            seen.add(card.session_id)
            deduped.append(card)
        cards = deduped

    cards.sort(key=lambda card: (sort_key(card), card.session_id), reverse=True)
    return _apply_ontology_alignment(
        cards,
        liveness=liveness,
        probes=probes,
        onto_by_sid=onto_by_sid,
    )


_DISPATCH_TEXT_RECEIPT_RE = re.compile(
    r"\[dispatched\][^\n]*\bjob_id=(disp-[A-Za-z0-9_-]{4,64})\b"
)
_DISPATCH_JSON_STATUS_RE = re.compile(r'"status"\s*:\s*"dispatched"')
_DISPATCH_JSON_JOB_ID_RE = re.compile(r'"job_id"\s*:\s*"(disp-[A-Za-z0-9_-]{4,64})"')


def _extract_deterministic_dispatch_job_id(body: Any) -> str | None:
    """仅从确定性工具回执格式提取 ``job_id``，严禁对自然语言正文做模糊匹配。"""
    if not isinstance(body, str) or "disp-" not in body:
        return None
    m = _DISPATCH_TEXT_RECEIPT_RE.search(body)
    if m:
        return m.group(1)
    if _DISPATCH_JSON_STATUS_RE.search(body):
        jm = _DISPATCH_JSON_JOB_ID_RE.search(body)
        if jm:
            return jm.group(1)
    return None


def _annotate_dispatch_job_ids(
    session_id: str,
    records: list[UnifiedRecord],
) -> list[UnifiedRecord]:
    """为统一记录流中的派遣类 ``tool.call`` / ``tool.result`` 附带确定性 ``dispatch_job_id``。"""
    if not records:
        return records

    call_id_to_job_id: dict[str, str] = {}
    has_tool_records = False

    # 1. 从 tool.result 的确定性 [dispatched] / JSON 回执中提取 job_id
    for rec in records:
        if rec.kind == "tool.call":
            has_tool_records = True
        elif rec.kind == "tool.result":
            has_tool_records = True
            jid = _extract_deterministic_dispatch_job_id(rec.payload.get("body"))
            if jid:
                rec.payload["dispatch_job_id"] = jid
                cid = rec.payload.get("call_id")
                if isinstance(cid, str) and cid.strip():
                    call_id_to_job_id[cid.strip()] = jid

    if not has_tool_records:
        return records

    # 2. 补充账本中持久化绑定的 caller_tool_call_id -> job_id（纯只读内存桶）
    with contextlib.suppress(Exception):
        from frago.session import async_dispatch

        for job in async_dispatch.list_dispatch_jobs(
            caller_session_id=session_id,
            active_only=False,
            _reconcile=False,
            readonly=True,
        ):
            ctid = getattr(job, "caller_tool_call_id", None)
            if isinstance(ctid, str) and ctid.strip() and job.job_id:
                call_id_to_job_id.setdefault(ctid.strip(), job.job_id)

    if not call_id_to_job_id:
        return records

    # 3. 反向锚定配对的 tool.call / tool.result
    for rec in records:
        if rec.kind not in ("tool.call", "tool.result"):
            continue
        if rec.payload.get("dispatch_job_id"):
            continue
        cid = rec.payload.get("call_id")
        if isinstance(cid, str) and cid.strip() in call_id_to_job_id:
            rec.payload["dispatch_job_id"] = call_id_to_job_id[cid.strip()]

    return records


def read_records(
    session_id: str,
    after: int = 0,
    limit: int = DEFAULT_LIMIT,
    tail: bool = False,
) -> list[UnifiedRecord]:
    """取这场会话从 ``after`` 起的统一记录，最多 ``limit`` 条。

    ``after`` 是**本批第一条的 ``seq``，闭区间起点**：``after=0`` 从头取，拿到的第一条
    ``seq`` 就是 0；下一批传上一批末条的 ``seq`` 加一。

    ``after`` 不是绝对下标——会话被重新解析后 ``seq`` 可能变，界面拿着过期的游标会错位，
    过期时从 0 重拉。

    ``tail=True`` 时忽略 ``after``，取整场**最后** ``limit`` 条。中栏打开会话要直接落在
    最新内容上；从头一页页翻到尾会把大会话整个塞进浏览器。

    ``limit`` 上限硬卡在 :data:`MAX_LIMIT`。分页是硬要求不是礼貌：单条工具结果见过 7.2
    万字符、单条用户消息见过 22 万字符，一次拉整场大会话会把浏览器打死。
    """
    family = detect_family(session_id)
    adapter = adapters.get_adapter(family)
    count = min(max(limit, 1), MAX_LIMIT)
    if tail:
        records = adapter.to_unified(session_id, 0, count, tail=True)
    else:
        start = max(after, 0)
        records = adapter.to_unified(session_id, start, count)
    return _annotate_dispatch_job_ids(session_id, records)


def read_raw(session_id: str, record_id: str) -> dict[str, Any] | None:
    """取单条记录的原文，取不到返回 None。

    **报错类记录恒返回 None。** 那条原文的响应头里带着 Cloudflare 的登录凭据，连入口
    都不给挂——这是安全约束不是可选项。两家的翻译层各自在自己那侧硬拦（Claude Code 侧
    查 ``is_raw_readable()``，opencode 侧认报错记录的编号后缀），服务层再拦一道回 403，
    三道都不能省。

    会话编号形状不认时抛 :class:`UnknownSessionFamily`，NEVER 猜一家试试——猜错会把另一
    家的编号拿去翻空档案，翻出 None，看起来像"这条记录不存在"。
    """
    family = detect_family(session_id)
    return adapters.get_adapter(family).read_raw(session_id, record_id)


class SessionDeleteUnsupported(RuntimeError):
    """这一家的会话还没有删除入口。

    它守着**以后**：``detect_family`` 多加一家、而 ``delete_session`` 还没跟上时，
    落进别家的删法里比报错危险得多——删的东西不一样，出了事没人看得出是这里错的。
    """


class SessionFilesMissing(FileNotFoundError):
    """这场会话在本机的原始记录已经不在了。"""


@dataclass(frozen=True)
class DeletedSession:
    """一场会话删掉之后的如实交代。

    ``removed`` 与 ``problems`` 都是可以直接摆到界面上的人话：前者说删掉了哪几样，
    后者说哪一样没删干净。**"删没删成"不看这个结构**——删不成一律抛异常；能返回就
    说明主要目的（会话清单里不再有它）已经达成，``problems`` 只是收尾上的瑕疵。
    把一件已经做成的事说成没做成，人会以为要重来一遍。
    """

    session_id: str
    family: RecordFamily
    removed: list[str]
    problems: list[str] = field(default_factory=list)


def delete_session(session_id: str) -> DeletedSession:
    """删掉一场会话，让它从会话清单里消失。

    四种结局，调用方各说各话：

    - 编号不属于任何一家 → 抛 :class:`UnknownSessionFamily`；
    - 本机已经没有这场会话 → 抛 :class:`SessionFilesMissing`；
    - 这一家没有删除入口 → 抛 :class:`SessionDeleteUnsupported`；
    - 引擎拒绝动手 → 抛 :class:`~frago.session.engine_cli.EngineCliFailed`。

    **五家走两种路。** Claude Code、CoreAgent 与 agy 直接删本机落盘：前两家是一个 JSONL
    （外加 Claude Code 那边的同名目录），agy 是摘要库单表那一行加按会话编号隔离的独立目录、
    单会话库与缓存键值（详见 :func:`frago.session.agy_store.delete_session_files`）。
    codex 与 opencode 借引擎自己的删除命令——不是偷懒，是因为它们的会话横跨多张无外键约束
    的表与事件流水，对着别人的库手写 ``DELETE`` 只会留下看不见的残渣（详见
    :mod:`frago.session.engine_cli` 开头）。

    **删掉引擎侧那一场之后，顺手摘掉 frago 这边指着它的映射。** 映射的键是 frago 侧
    的编号、值是引擎侧的编号，驱动碰见失效映射会自己清，但那是下一次起会话时的事；
    在那之前，已删的会话仍以「已认领」的样子留在映射里。摘不干净不算删除失败，
    如实放进 ``problems``。

    **这不等于抹掉这场会话存在过。** 删的是引擎自己那份原始记录；frago 在
    ``~/.frago/sessions/`` 下另存的副本不跟着动，命令行检索仍找得到它。这一步只承诺
    一件事：会话清单里不再有它。
    """
    sid = session_id.strip()
    family = detect_family(sid)

    if family == "claude-code":
        files = claude_code_records.delete_session_files(sid)
        if files is None:
            raise SessionFilesMissing(f"本机已经找不到这场会话的原始记录了：{sid}")
        removed = [f"原始记录 {files.file}"]
        if files.directory_removed:
            removed.append(f"会话目录 {files.directory}")
        return DeletedSession(sid, family, removed, list(files.problems))

    if family == "coreagent":
        files = coreagent_store.delete_session_files(sid)
        if files is None:
            raise SessionFilesMissing(f"本机已经找不到这场 CoreAgent 会话的记录了：{sid}")
        return DeletedSession(sid, family, [f"会话记录 {files.file}"], list(files.problems))

    if family == "opencode":
        if not opencode_store.session_exists(sid):
            raise SessionFilesMissing(f"opencode 库里已经没有这场会话了：{sid}")
        output = opencode_store.delete_session(sid)
        dropped = _drop_pointing_bindings(sid, opencode_store.drop_bindings_pointing_at)
        return DeletedSession(sid, family, [output or "opencode 里的会话记录"], dropped)

    if family == "codex":
        if not codex_store.find_rollout(sid):
            raise SessionFilesMissing(f"codex 那边已经没有这场会话了：{sid}")
        output = codex_store.delete_session(sid)
        dropped = _drop_pointing_bindings(sid, codex_store.drop_bindings_pointing_at)
        return DeletedSession(sid, family, [output or "codex 里的会话记录"], dropped)

    if family == "agy":
        files = agy_store.delete_session_files(sid)
        if files is None:
            raise SessionFilesMissing(f"agy 那边已经没有这场会话了：{sid}")
        dropped = _drop_pointing_bindings(sid, agy_store.drop_bindings_pointing_at)
        return DeletedSession(sid, family, list(files.removed), [*files.problems, *dropped])

    # 五家都在上面各归各的。走到这里说明 `detect_family` 认出了一个本函数还不认识的家
    # ——NEVER 让它落进上面任何一条分支：拿别家的删法去删这一家，删的东西不一样，出了事
    # 没人看得出是这里错的。
    raise SessionDeleteUnsupported(f"{family} 的会话还没有删除入口")


def _drop_pointing_bindings(sid: str, drop: Callable[[str], list[str]]) -> list[str]:
    """摘掉指向这场会话的 frago 映射，回"没摘干净"的那句话（摘干净了就是空表）。

    摘不干净 NEVER 让整个删除失败：要的结果（清单里不再有它）已经达成。但也不能吞
    ——映射里留着一个永远匹配不上的编号，是下一次起会话时才发作的那种毛病。
    """
    try:
        dropped = drop(sid)
    except OSError as exc:
        return [f"frago 这边指向它的会话映射没摘掉：{exc}"]
    if dropped:
        logger.info("dropped %d binding(s) pointing at deleted session %s", len(dropped), sid)
    return []
