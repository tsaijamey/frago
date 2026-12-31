"""codex 会话记录（rollout JSONL）的读取层。

codex 把每个会话写成一个 JSONL «rollout» 文件，落在
``$CODEX_HOME/sessions/<YYYY>/<MM>/<DD>/rollout-<本地时间>-<session_id>.jsonl``。
每行一条记录，形如 ``{"type": ..., "payload": {...}}``，本模块只认其中四类：

``session_meta``
    首行。带 ``session_id`` / ``cwd`` / ``timestamp``，是会话身份与归属目录的来源。
``event_msg`` → ``task_started`` / ``task_complete``
    一轮的开始与结束。``task_complete`` 带 ``turn_id``、``last_agent_message``
    （本轮终答，可能为 null）与可选的 ``error``。这是本模块判「本轮答完没有」的
    **唯一权威**，读屏只是它不可用时的退路。
``response_item``
    模型侧的结构化条目：``message``（含 role）、``function_call`` 与
    ``function_call_output``、``reasoning``。会话归档与流式据此还原对话。

与 opencode 的差别只有存储介质（文件 vs SQLite），身份问题是同一个：codex 不接受
「用我给的 id 建会话」，只接受 ``codex resume <id>`` 续接，所以一个新会话的 id 是
**认领**来的——按工作目录 + 起始时间窗从 rollout 目录里挑出那个刚建的文件。认领
结果落在 ``~/.frago/codex-sessions.json``，与 opencode 的映射文件同一套做法。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.compat import strip_windows_drive_leading_slash
from frago.session.engine_cli import run_engine_command

logger = logging.getLogger(__name__)

# frago 侧的身份映射文件：frago 会话标识 → codex 原生会话 id。设备本地产物，
# 与 opencode 的映射文件同级同规格。
BINDINGS_PATH = Path.home() / ".frago" / "codex-sessions.json"

# 完成探针每次回读的字节数。rollout 文件是整段对话的流水账，长会话能到几十 MB，
# 而探针在一轮里要被调用几十次——每次整读一遍是没必要的开销。一轮的
# ``task_started`` / ``task_complete`` 永远贴在文件末尾，故只回读末段。
#
# 判定逻辑本身 NEVER 依赖窗口罩得住 ``task_started``：它只看「窗口里最后出现的是
# 开始还是结束」，某一轮的工具输出撑爆窗口把开始记录挤出去时，结论依然正确。
_TAIL_BYTES = 256 * 1024


# ── 路径 ────────────────────────────────────────────────────────────
def get_codex_home() -> Path:
    """codex 的家目录。``CODEX_HOME`` 优先——codex 自己就是这么解析的。"""
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def is_codex_present() -> bool:
    """codex 在这台机器上看起来装了没有。"""
    return get_codex_home().is_dir() or shutil.which("codex") is not None


def sessions_root() -> Path:
    """rollout 文件的根目录（不创建）。"""
    return get_codex_home() / "sessions"


def normalize_directory(directory: str) -> str:
    """把工作目录归一化到解析过软链接的真实路径。

    codex 的 ``session_meta.cwd`` 记的是真实路径：macOS 上 ``/tmp`` 是指向
    ``/private/tmp`` 的软链接，tmux 以 ``-c /tmp/x`` 起来时会话自己看到的 cwd 还是
    ``/tmp/x``。不归一化就精确匹配，认领永远落空，而且是**静默**落空——认不到就
    没有绑定，完成探针全程弃权，本轮悄悄退回读屏。
    同时先剥掉 Windows 盘符前多余的前导斜杠（如 ``/C:/Users/...``）。
    """
    cleaned = strip_windows_drive_leading_slash(directory)
    try:
        return os.path.realpath(cleaned)
    except OSError:
        return cleaned


# ── rollout 文件定位 ────────────────────────────────────────────────
@dataclass(frozen=True)
class RolloutMeta:
    """一个 rollout 文件的门面信息（首行 ``session_meta``）。"""

    session_id: str
    path: Path
    cwd: str
    started_at: datetime | None
    mtime: float


def _iter_rollout_paths() -> list[Path]:
    """列出全部 rollout 文件，按修改时间从新到旧。

    目录不存在 / 不可读时返回空列表，NEVER 抛——codex 没装、或者还没跑过任何
    会话，都是完全正常的状态。
    """
    root = sessions_root()
    try:
        paths = list(root.glob("*/*/*/rollout-*.jsonl"))
    except OSError as exc:
        logger.debug("codex rollout listing failed: %s", exc)
        return []
    stamped: list[tuple[float, Path]] = []
    for path in paths:
        try:
            stamped.append((path.stat().st_mtime, path))
        except OSError:
            continue
    stamped.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in stamped]


def _read_meta(path: Path) -> RolloutMeta | None:
    """读一个 rollout 的首行 ``session_meta``。读不出来返回 None。

    只读首行：``session_meta`` 是 codex 写进去的第一条记录，为了拿会话 id 去整读
    一个几十 MB 的流水账没有道理。
    """
    try:
        with path.open("r", encoding="utf-8") as fh:
            first = fh.readline()
    except OSError as exc:
        logger.debug("codex rollout meta read failed for %s: %s", path, exc)
        return None
    if not first.strip():
        return None
    try:
        record = json.loads(first)
    except (ValueError, TypeError):
        return None
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    session_id = payload.get("session_id") or payload.get("id")
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return RolloutMeta(
        session_id=session_id,
        path=path,
        cwd=str(payload.get("cwd") or ""),
        # 起始时刻认 payload 里那一份，它没有时退回整条记录的时间戳：认领拿它当判据
        # （见 ``claim_session``），少一处可比的地方就等于那一场永远认不回来。
        started_at=_parse_timestamp(payload.get("timestamp") or record.get("timestamp")),
        mtime=mtime,
    )


def _parse_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def find_rollout(session_id: str) -> Path | None:
    """定位某个 codex 会话的 rollout 文件。

    文件名里就带着会话 id，故先按名字直接 glob；命中不了才退回逐个读首行——
    codex 换过一次文件名格式的话，慢路径仍然能找到。
    """
    root = sessions_root()
    try:
        direct = sorted(root.glob(f"*/*/*/rollout-*-{session_id}.jsonl"))
    except OSError:
        direct = []
    if direct:
        return direct[-1]
    for path in _iter_rollout_paths():
        meta = _read_meta(path)
        if meta is not None and meta.session_id == session_id:
            return path
    return None


def session_meta(session_id: str) -> RolloutMeta | None:
    """某个 codex 会话的门面信息（会话 id / 工作目录 / 起始时刻）。找不到时 None。

    续接一场已有会话时要知道它当初跑在哪个目录：``codex resume <id>`` 本身不带目录，
    tmux 在哪儿起会话，codex 的工作目录就是哪儿。目录给错了续接照样成功，但 agent
    看到的是另一个仓库——比起不了还难发现，所以调用方 MUST 拿这个目录去起会话。
    """
    path = find_rollout(session_id)
    if path is None:
        return None
    return _read_meta(path)


def list_sessions_by_ids(
    session_ids: Collection[str],
    *,
    allow_full_fallback: bool = False,
) -> list[RolloutMeta]:
    """按给定 session_id 集合精准读取 codex rollout 元数据（不触发全目录树慢遍历，除非显式允许）。"""
    ids = [sid for sid in dict.fromkeys(session_ids) if isinstance(sid, str) and sid]
    if not ids:
        return []
    root = sessions_root()
    if not root.is_dir():
        return []
    metas_by_sid: dict[str, RolloutMeta] = {}
    missing: set[str] = set()
    if len(ids) == 1:
        sid = ids[0]
        try:
            direct = sorted(root.glob(f"*/*/*/rollout-*-{sid}.jsonl"))
        except OSError:
            direct = []
        if direct:
            meta = _read_meta(direct[-1])
            if meta is not None and meta.session_id == sid:
                metas_by_sid[sid] = meta
            else:
                missing.add(sid)
        else:
            missing.add(sid)
    else:
        suffix_to_sid = {f"-{sid}.jsonl": sid for sid in ids}
        tail_len = min(len(k) for k in suffix_to_sid)
        by_tail: dict[str, list[tuple[str, str]]] = {}
        for suffix, sid in suffix_to_sid.items():
            by_tail.setdefault(suffix[-tail_len:], []).append((suffix, sid))
        matched_paths: dict[str, list[Path]] = {}
        try:
            with os.scandir(root) as y_it:
                for y_ent in y_it:
                    if not y_ent.is_dir():
                        continue
                    try:
                        with os.scandir(y_ent.path) as m_it:
                            for m_ent in m_it:
                                if not m_ent.is_dir():
                                    continue
                                try:
                                    with os.scandir(m_ent.path) as d_it:
                                        for d_ent in d_it:
                                            if not d_ent.is_dir():
                                                continue
                                            try:
                                                with os.scandir(d_ent.path) as f_it:
                                                    for f_ent in f_it:
                                                        fname = f_ent.name
                                                        if not (
                                                            fname.startswith("rollout-")
                                                            and fname.endswith(".jsonl")
                                                            and len(fname) >= tail_len
                                                        ):
                                                            continue
                                                        cands = by_tail.get(fname[-tail_len:])
                                                        if not cands:
                                                            continue
                                                        for suffix, sid in cands:
                                                            if fname.endswith(suffix):
                                                                matched_paths.setdefault(
                                                                    sid, []
                                                                ).append(Path(f_ent.path))
                                                                break
                                            except OSError:
                                                continue
                                except OSError:
                                    continue
                    except OSError:
                        continue
        except OSError:
            pass
        for sid in ids:
            paths = sorted(matched_paths.get(sid, ()))
            if paths:
                meta = _read_meta(paths[-1])
                if meta is not None and meta.session_id == sid:
                    metas_by_sid[sid] = meta
                    continue
            missing.add(sid)
    if missing and allow_full_fallback:
        for path in _iter_rollout_paths():
            meta = _read_meta(path)
            if meta is None or meta.session_id not in missing:
                continue
            prev = metas_by_sid.get(meta.session_id)
            if prev is None or meta.mtime > prev.mtime:
                metas_by_sid[meta.session_id] = meta
    metas = list(metas_by_sid.values())
    metas.sort(key=lambda m: (m.mtime, m.session_id), reverse=True)
    return metas


def session_exists(session_id: str) -> bool:
    """该 codex 会话的记录还在不在。

    ``sessions/`` 整个不存在时返回 True：读不到不等于会话没了，NEVER 因为一次
    读不到就把一条好绑定清掉（与 opencode 侧同一条原则）。
    """
    if not sessions_root().is_dir():
        return True
    return find_rollout(session_id) is not None


def delete_session(session_id: str) -> str:
    """叫 codex 自己把这场会话永久删掉，回它吐出来的那句话。

    **不自己动手删文件。** 一场 codex 会话不只躺在 rollout 文件里：会话标题、分页
    历史、被引用过的目标分别记在 ``thread_history_1.sqlite``、``state_5.sqlite`` 与
    ``history.jsonl`` 里，还有若干 ``-wal`` / ``-shm`` 边车。只把 rollout 文件删掉，
    会话清单里是没了，但 codex 自己那边仍留着半场会话——两边从此各说各话，而界面上
    看不出哪边是真的。``codex delete`` 是它给这条路留的口子，交给它。

    "本机已经没有了"这条**不在这里判**。判据在上游（``find_rollout`` 就是会话清单
    取数用的那一个），上游没拦住才会走到这儿；走到这儿还失败，那就是真失败，如实抛。

    **必须带 ``--force``。** codex 从 0.15x 起删除前要人在终端里确认，标准输入接的是
    空设备时它直接拒绝（"cannot confirm session deletion without an interactive
    terminal"）。人在界面上点过确认了，这里不再问第二遍。``--force`` 要求传的是 UUID
    而不是会话名，``session_id`` 取自 rollout 文件，本来就是 UUID。
    """
    return run_engine_command("codex", ["delete", "--force", session_id]).output


def _started_at(meta: RolloutMeta) -> float | None:
    """这场会话开始的时刻（epoch 秒）。首行没写时间戳时返回 None。

    判不出来就 NEVER 认它，而不是退回文件时间——退回 mtime 正是要治的那个错，见
    :func:`claim_session`。
    """
    return meta.started_at.timestamp() if meta.started_at is not None else None


def bound_session_ids() -> set[str]:
    """映射表里已经认出去的 codex 会话编号。

    认领时拿它排除：一个编号只属于一个 frago 会话。两场会话把同一个编号各认一遍，
    等于把两场对话的记录接到一起，页面上谁也认不出自己那一场。
    """
    out: set[str] = set()
    for entry in _load_bindings().values():
        value = entry.get("codex_session_id")
        if isinstance(value, str) and value:
            out.add(value)
    return out


def claim_session(directory: str, since_ms: int) -> str | None:
    """认领会话：取工作目录匹配、**起始时刻**在 ``since_ms`` 之后、且还没被认过的那个。

    判据是这场会话**什么时候开始**，不是它那个 rollout 文件最后被动过是什么时候。
    两者在真实现场会分家：同一个目录里几乎同时起了两场会话时，先起的那场只要还在
    干活，它的文件就一直被写、mtime 一直最新；按 mtime 挑，后起的那场就会把**别人
    正在写的那一场**认成自己。20261009 就是这么错的——两个 frago 句柄绑到了同一个
    codex 编号，其中一个句柄的对话从此在页面上认不出来（完成探针去读别人的 rollout，
    永远等不到自己这一轮结束），它真正的那场会话也没人管，写者锁一直攥在手里。
    起始时刻取自首行的 ``session_meta.timestamp``：那是会话建出来的那一刻，后续写入
    不会改动它。

    锚点之后**最早**起的那个才是这一次新建出来的，所以比的是"最小"而不是"最新"。
    同目录里同时还有别人刚起的会话时，按 mtime 挑或者按最晚挑都会挑错人。

    已经认给别人的编号跳过（见 :func:`bound_session_ids`）。目录先按真实路径比，未
    命中再按调用方给的原值比一次，两侧都试过才不会因为软链接差异静默落空。找不到
    返回 None，NEVER 抛。
    """
    candidates = {normalize_directory(directory), directory}
    since_s = since_ms / 1000.0
    taken = bound_session_ids()
    best: tuple[float, str] | None = None
    for path in _iter_rollout_paths():
        try:
            if path.stat().st_mtime < since_s:
                # 列表按 mtime 降序，比锚点还旧的不会再变新，可以收工。这一刀只用来
                # 剪枝——认不认它由下面的起始时刻说了算。
                break
        except OSError:
            continue
        meta = _read_meta(path)
        if meta is None or meta.session_id in taken:
            continue
        if meta.cwd not in candidates and normalize_directory(meta.cwd) not in candidates:
            continue
        started = _started_at(meta)
        if started is None or started < since_s:
            continue
        if best is None or started < best[0]:
            best = (started, meta.session_id)
    return best[1] if best else None


def list_sessions(limit: int | None = None) -> list[RolloutMeta]:
    """列出本机的 codex 会话，最新在前。供会话索引 / WebUI 列表用。"""
    out: list[RolloutMeta] = []
    for path in _iter_rollout_paths():
        meta = _read_meta(path)
        if meta is None:
            continue
        out.append(meta)
        if limit is not None and len(out) >= limit:
            break
    return out


# ── 记录读取 ────────────────────────────────────────────────────────
def _iter_records(path: Path, *, tail_bytes: int | None = None) -> list[dict[str, Any]]:
    """把一个 rollout 读成记录列表；坏行跳过。

    ``tail_bytes`` 给定时只回读末段，并丢弃第一条（很可能被切成半行）的残缺行。
    """
    try:
        if tail_bytes is None:
            text = path.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()
        else:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > tail_bytes:
                    fh.seek(size - tail_bytes)
                    chunk = fh.read()
                    # 首行多半被从中间切断，丢掉它。
                    _, _, chunk = chunk.partition(b"\n")
                else:
                    chunk = fh.read()
            lines = chunk.decode("utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.debug("codex rollout read failed for %s: %s", path, exc)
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


def _payload(record: dict[str, Any]) -> dict[str, Any]:
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else {}


@dataclass(frozen=True)
class CodexTurn:
    """从 rollout 读出的最新一轮。"""

    turn_id: str | None
    """本轮的 ``turn_id``；同时充当去重锚点（每轮唯一）。"""

    done: bool
    """本轮是否已终结（末尾最后出现的是 ``task_complete`` / ``turn_aborted`` / ``request_user_input`` 而不是 ``task_started``）。"""

    text: str
    """本轮终答。``task_complete.last_agent_message`` 优先，缺失时回落到本轮最后
    一条 assistant 消息的正文。"""

    error: str | None
    """codex 给这一轮标的错误（如 provider 拒绝）；正常收尾时为 None。"""

    stop_reason: str | None = None
    """本轮终结原因（``end_turn`` / ``turn_aborted`` / ``request_user_input``）；未终结时为 None。"""

    last_stop_at: str | None = None
    """本轮终结记录的 ISO8601 时间戳；未终结时为 None。"""

    tool_decision_cards: tuple[dict[str, Any], ...] = ()
    """本轮工具调用通过 ``frago (app )?ask`` 产出的结构化决策卡列表。"""


def latest_turn_from_path(path: Path) -> CodexTurn | None:
    """从指定 rollout JSONL 文件读取最新一轮的完成状态、停止时刻与终答。"""
    records = _iter_records(path, tail_bytes=_TAIL_BYTES)
    if not records:
        return None

    from frago.decision_inbox.card_parser import extract_tool_decision_card_if_valid

    started_turn: str | None = None
    complete: dict[str, Any] | None = None
    last_is_complete = False
    assistant_text: str | None = None
    stop_reason: str | None = None
    last_stop_at: str | None = None
    turn_tool_calls: dict[str, tuple[str, Any]] = {}
    turn_tool_cards: list[dict[str, Any]] = []

    for record in records:
        payload = _payload(record)
        kind = payload.get("type")
        rec_ts = _parse_timestamp(payload.get("timestamp") or record.get("timestamp"))
        iso_ts = rec_ts.isoformat() if rec_ts is not None else None
        if record.get("type") == "event_msg":
            if kind == "task_started":
                started_turn = payload.get("turn_id") or started_turn
                last_is_complete = False
                stop_reason = None
                last_stop_at = None
                turn_tool_calls.clear()
                turn_tool_cards.clear()
            elif kind == "task_complete":
                complete = payload
                last_is_complete = True
                stop_reason = "end_turn"
                last_stop_at = iso_ts
            elif kind == "turn_aborted":
                complete = payload
                last_is_complete = True
                stop_reason = str(payload.get("reason") or "turn_aborted")
                last_stop_at = iso_ts
            elif kind == "request_user_input":
                complete = payload
                last_is_complete = True
                stop_reason = "request_user_input"
                last_stop_at = iso_ts
            elif kind == "agent_message":
                msg = payload.get("message")
                if isinstance(msg, str) and msg.strip():
                    assistant_text = msg.strip()
        elif record.get("type") == "response_item":
            if kind == "message" and payload.get("role") == "assistant":
                text = _message_text(payload)
                if text:
                    assistant_text = text
            elif kind in ("function_call", "custom_tool_call"):
                call_id = str(payload.get("call_id") or payload.get("id") or "").strip()
                tname = str(payload.get("name") or "").strip()
                targs = payload.get("arguments")
                if targs is None:
                    targs = payload.get("input")
                if call_id:
                    turn_tool_calls[call_id] = (tname, targs)
            elif kind in ("function_call_output", "custom_tool_call_output"):
                call_id = str(payload.get("call_id") or payload.get("id") or "").strip()
                paired = turn_tool_calls.get(call_id) if call_id else None
                if paired is not None:
                    raw_output = payload.get("output")
                    output_text = (
                        raw_output
                        if isinstance(raw_output, str)
                        else json.dumps(raw_output, ensure_ascii=False)
                        if raw_output is not None
                        else ""
                    )
                    is_err = bool(payload.get("is_error") is True)
                    if (
                        not is_err
                        and isinstance(output_text, str)
                        and re.search(r"(?i)process exited with code\s+[1-9]\d*", output_text)
                    ):
                        # Codex exec output envelope often encodes "Process exited with code N"
                        is_err = True
                    detail = extract_tool_decision_card_if_valid(
                        paired[0], paired[1], output_text, is_error=is_err
                    )
                    if detail is not None:
                        turn_tool_cards.append(detail)

    cards_tuple = tuple(turn_tool_cards)
    if complete is None and not last_is_complete:
        # 窗口里只有开始、没有结束：本轮还在跑。
        return CodexTurn(
            turn_id=started_turn,
            done=False,
            text="",
            error=None,
            stop_reason=None,
            last_stop_at=None,
            tool_decision_cards=cards_tuple,
        )
    if not last_is_complete:
        return CodexTurn(
            turn_id=started_turn,
            done=False,
            text="",
            error=None,
            stop_reason=None,
            last_stop_at=None,
            tool_decision_cards=cards_tuple,
        )

    payload = complete or {}
    final = payload.get("last_agent_message") or payload.get("message")
    text = final if isinstance(final, str) and final.strip() else (assistant_text or "")
    error = payload.get("error")
    if isinstance(error, dict):
        error = error.get("message") or json.dumps(error, ensure_ascii=False)
    elif error is not None and not isinstance(error, str):
        error = str(error)
    return CodexTurn(
        turn_id=payload.get("turn_id") or started_turn,
        done=True,
        text=text,
        error=error or None,
        stop_reason=stop_reason or "end_turn",
        last_stop_at=last_stop_at,
        tool_decision_cards=cards_tuple,
    )


def latest_turn(session_id: str) -> CodexTurn | None:
    """读该会话最新一轮的完成状态与终答。定位不到 / 读不出时返回 None。

    判据只看**末段里最后出现的是开始还是结束**：``task_complete`` 在后就是答完，
    ``task_started`` 在后就是还在跑。这样即使某一轮的工具输出把 ``task_started``
    挤出回读窗口，结论依然正确——而按「配对 turn_id」判就会在那种情况下永远判不出
    答完，本轮空等到超时。
    """
    path = find_rollout(session_id)
    if path is None:
        return None
    return latest_turn_from_path(path)


def _message_text(payload: dict[str, Any]) -> str:
    """把一条 ``message`` 记录的正文拼出来。

    ``content`` 是分块数组，每块形如 ``{"type": "output_text", "text": ...}``。
    非文本块（图片等）没有可拼的正文，跳过。
    """
    content = payload.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
    return "".join(parts).strip()


# ── 记录归一化（流式与归档共用） ────────────────────────────────────
RECORD_USER_TEXT = "user_text"
RECORD_TEXT = "text"
RECORD_TOOL_CALL = "tool_call"
RECORD_TOOL_RESULT = "tool_result"


def record_payloads(
    record: dict[str, Any], session_id: str, *, include_user: bool = False
) -> list[tuple[str, dict[str, Any]]]:
    """把一条 rollout 记录翻成 0~1 条 ``(种类, 归一化记录字典)``。

    记录字典就是 ``session.monitor`` 的 codex adapter 的入参形状。种类只告诉调用方
    这是用户正文 / 助手正文 / 工具调用 / 工具结果，adapter 不看它。

    取哪几类记录是有讲究的。rollout 里同一句话往往出现两遍——一遍是发给模型的
    ``response_item``，一遍是给界面看的 ``event_msg``——而两者的内容并不等价：

    - 用户那半轮取 ``event_msg`` 的 ``user_message``，**不取** ``response_item``
      的 user 消息。后者里混着 codex 自己拼进去的 ``<environment_context>``，取它
      会让会话详情里每条用户消息都顶着一段环境说明，真正的提问被淹没。
    - 助手那半轮取 ``event_msg`` 的 ``agent_message``，只要 ``final_answer`` 这一
      相位，中途的阶段性发言不算终答。
    - frago 经钩子注入的上下文在 rollout 里是 ``role: developer`` 的消息。这里一条
      都不取，注入因此天然不会回流进归档——不像 opencode 那边得把注入从用户正文里
      再剥一次。
    - 工具调用与结果取 ``response_item``，它们只有这一种表示。
    - ``reasoning`` / ``token_count`` / ``world_state`` / ``turn_context`` 等一律丢弃。

    ``include_user`` 为假时不产出用户那半轮：实时流里用户消息由主路径自己投递，
    重复投会在前端出现两遍；归档要它。
    """
    kind = record.get("type")
    payload = _payload(record)
    inner = payload.get("type")
    timestamp = _parse_timestamp(record.get("timestamp")) or datetime.now()
    base = {
        "session_id": session_id,
        "timestamp": timestamp,
        "role": "assistant",
    }

    if kind == "event_msg":
        if inner == "user_message":
            if not include_user:
                return []
            text = payload.get("message")
            if not isinstance(text, str) or not text.strip():
                return []
            return [
                (
                    RECORD_USER_TEXT,
                    {
                        **base,
                        "role": "user",
                        "uuid": f"user_message:{record.get('timestamp')}",
                        "content": text,
                    },
                )
            ]
        if inner == "agent_message":
            if payload.get("phase") not in (None, "final_answer"):
                return []
            text = payload.get("message")
            if not isinstance(text, str) or not text.strip():
                return []
            return [
                (
                    RECORD_TEXT,
                    {
                        **base,
                        "uuid": f"agent_message:{record.get('timestamp')}",
                        "content": text,
                    },
                )
            ]
        return []

    if kind != "response_item":
        return []

    if inner == "function_call":
        call_id = payload.get("call_id") or payload.get("id") or ""
        return [
            (
                RECORD_TOOL_CALL,
                {
                    **base,
                    "uuid": str(payload.get("id") or call_id),
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "name": payload.get("name") or "",
                            "input": _decode_arguments(payload.get("arguments")),
                        }
                    ],
                },
            )
        ]

    if inner == "custom_tool_call":
        call_id = payload.get("call_id") or payload.get("id") or ""
        patch = payload.get("input")
        return [
            (
                RECORD_TOOL_CALL,
                {
                    **base,
                    "uuid": str(payload.get("id") or call_id),
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "name": payload.get("name") or "",
                            "input": {"input": patch} if isinstance(patch, str) else {},
                        }
                    ],
                },
            )
        ]

    if inner in ("function_call_output", "custom_tool_call_output"):
        call_id = payload.get("call_id") or ""
        output_str = extract_tool_output_text(payload.get("output"))
        is_error = is_tool_output_error(payload, output_str)
        return [
            (
                RECORD_TOOL_RESULT,
                {
                    **base,
                    "uuid": str(payload.get("id") or f"{call_id}:result"),
                    "content": "",
                    "tool_results": [
                        {
                            "tool_use_id": call_id,
                            "content": output_str,
                            "is_error": is_error,
                        }
                    ],
                },
            )
        ]

    return []


_TOOL_EXIT_CODE_RE = re.compile(
    r"^(?:exit\s+code\s*:\s*(-?\d+)|(?:process|command)\s+exited\s+with\s+code\s+(-?\d+))\b",
    re.IGNORECASE,
)


def extract_tool_output_text(raw: Any) -> str:
    """将 Codex ``function_call_output`` / ``custom_tool_call_output`` 的 ``output`` 展开为文本。

    同时兼容传统 ``str`` 与新版 Codex 的 ``list[dict]`` 分块形态（提取
    ``input_text`` / ``output_text`` / ``text`` 字段拼接），供 ``codex_store`` 与
    ``codex_records`` 共用，保证双侧展示口径完全一致（#173）。
    """
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text_val: str | None = None
                for key in ("text", "output_text", "input_text", "content"):
                    val = item.get(key)
                    if isinstance(val, str):
                        text_val = val
                        if val:
                            break
                if text_val is not None:
                    parts.append(text_val)
        return "\n".join(parts)
    if isinstance(raw, dict):
        for key in ("text", "output_text", "input_text", "output"):
            val = raw.get(key)
            if isinstance(val, str):
                return val
    return ""


def _header_lines_before_output(stripped: str) -> list[str]:
    """Return metadata header lines before any ``Output:`` marker (or just the first line)."""
    lines = stripped.splitlines()
    if not lines:
        return []
    header: list[str] = []
    for ln in lines[:10]:
        s = ln.strip()
        if s.lower() == "output:" or s.lower().startswith("output:"):
            return header or [lines[0].strip()]
        header.append(s)
    return [lines[0].strip()]


def is_tool_output_error(payload: dict[str, Any] | None, output_text: str) -> bool:
    """判定 Codex 工具回执是否失败（``codex_store`` 与 ``codex_records`` 唯一真源）。

    显式失败信号优先判错（``success=False`` / ``is_error=True`` / 结构化错误字段 /
    非零 ``Exit code`` / ``Process exited with code <n>`` / ``apply_patch verification failed`` /
    ``aborted by user``）；避免把未带 ``Exit code: 0`` 前缀的正常命令输出或空输出一律误判为失败。
    """
    if isinstance(payload, dict):
        if payload.get("success") is False or payload.get("is_error") is True:
            return True
        status = str(payload.get("status") or "").strip().lower()
        if status in {"error", "failed", "failure"}:
            return True
        err_val = payload.get("error")
        if err_val is True or (isinstance(err_val, str) and err_val.strip()):
            return True
        if isinstance(err_val, (dict, list)) and bool(err_val):
            return True

    stripped = (output_text or "").strip()
    if not stripped:
        return False

    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            meta = parsed.get("metadata")
            if isinstance(meta, dict):
                exit_code = meta.get("exit_code")
                if isinstance(exit_code, int) and not isinstance(exit_code, bool):
                    return exit_code != 0
            if parsed.get("success") is False or parsed.get("is_error") is True:
                return True
            if isinstance(parsed.get("error"), str) and parsed["error"].strip():
                return True
            inner_out = parsed.get("output")
            if isinstance(inner_out, str) and inner_out.strip():
                stripped = inner_out.strip()

    first = stripped.split("\n", 1)[0].strip()
    first_lower = first.lower()
    if first_lower.startswith(("apply_patch verification failed", "aborted by user")):
        return True

    for line in _header_lines_before_output(stripped):
        m = _TOOL_EXIT_CODE_RE.match(line)
        if m:
            raw_code = m.group(1) if m.group(1) is not None else m.group(2)
            return int(raw_code) != 0

    if first_lower.startswith(("exit code: 0", "script completed", "success.")):
        return False

    return False


def _decode_arguments(raw: Any) -> dict[str, Any]:
    """``function_call.arguments`` 是一段 JSON 文本；解不出来就当空参数。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ── 身份映射 ────────────────────────────────────────────────────────
def _load_bindings() -> dict[str, dict[str, Any]]:
    """读映射文件。不存在 / 损坏一律当"没有绑定"，NEVER 让调用方崩。"""
    try:
        raw = BINDINGS_PATH.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        logger.debug("codex bindings file corrupt, treated as empty")
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {k: v for k, v in parsed.items() if isinstance(v, dict)}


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


def get_binding(frago_session_id: str) -> str | None:
    """取该 frago 会话已认领的 codex 会话 id；没有则 None。"""
    entry = _load_bindings().get(frago_session_id)
    if not entry:
        return None
    value = entry.get("codex_session_id")
    return value if isinstance(value, str) and value else None


def bound_directory(codex_session_id: str) -> str | None:
    """从身份映射账本反查该 codex 会话认领时记下的工作目录；没有则 None。"""
    if not codex_session_id:
        return None
    for entry in _load_bindings().values():
        if entry.get("codex_session_id") == codex_session_id:
            directory = entry.get("directory")
            if isinstance(directory, str) and directory.strip():
                return directory.strip()
    return None


def put_binding(frago_session_id: str, codex_session_id: str, directory: str) -> None:
    """写入映射。一旦建立就不再重认（重认会让两个会话的记录互串）。"""
    bindings = _load_bindings()
    bindings[frago_session_id] = {
        "frago_session_id": frago_session_id,
        "codex_session_id": codex_session_id,
        "directory": normalize_directory(directory),
        "claimed_at": int(time.time() * 1000),
    }
    _save_bindings(bindings)


def drop_binding(frago_session_id: str) -> None:
    """清掉映射（如续接一个已被用户删掉的 codex 会话）。"""
    bindings = _load_bindings()
    if bindings.pop(frago_session_id, None) is None:
        return
    _save_bindings(bindings)


def drop_bindings_pointing_at(codex_session_id: str) -> list[str]:
    """清掉所有指向这场 codex 会话的映射，回被清掉的 frago 会话编号。

    有人把一场 codex 会话永久删掉之后，映射里那些还指着它的条目就永远匹配不上了。
    驱动那侧碰见失效映射会自己清（见 ``drivers/codex.py`` 的 ``session_exists`` 自愈），
    但那是**下一次起会话时**才发生的事；在那之前，删掉的会话仍以「已认领」的样子留在
    映射里。人是主动删的，顺手摘干净。

    方向是"按 codex 编号找 frago 编号"：映射的键是 frago 侧的编号，而人删的是引擎侧
    那一场，两边不是同一个编号空间，NEVER 拿删掉的那个编号直接去 ``pop`` 键。
    """
    bindings = _load_bindings()
    dropped = [
        key
        for key, entry in bindings.items()
        if entry.get("codex_session_id") == codex_session_id
    ]
    if not dropped:
        return []
    for key in dropped:
        del bindings[key]
    _save_bindings(bindings)
    return dropped
