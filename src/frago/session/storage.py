"""
Session Data Persistence Storage

Provides local storage capabilities for session data, including:
- Session directory creation and management
- metadata.json read/write
- steps.jsonl append write
- summary.json generation
- Session list queries
"""

import contextlib
import json
import logging
import os
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.session.models import (
    AgentType,
    MonitoredSession,
    SessionSource,
    SessionStatus,
    SessionStep,
    SessionSummary,
    StepType,
    ToolCallRecord,
    ToolCallStatus,
    ToolUsageStats,
)

logger = logging.getLogger(__name__)

# Default storage directory (legacy path; Phase 1 introduces ~/.frago/projects/{domain}/...)
DEFAULT_SESSION_DIR = Path.home() / ".frago" / "sessions"
DEFAULT_PROJECTS_DIR = Path.home() / ".frago" / "projects"

#: 会话目录里那份原文副本的文件名。同步程序（``session/sync.py``、
#: ``opencode_sync.py``、``codex_sync.py``）把各家 CLI 自己的转录逐字节镜像到这里，
#: 覆盖的是「你自己跑的会话」；而 ``metadata.json`` 只有 frago 亲自监控过的会话才有。
#: 所以「这场会话存不存在」要以目录里有没有原文副本为准，不是以有没有 metadata 为准。
RAW_FILENAME = "raw.jsonl"

#: 一条 ``status=running`` 的元数据，多久没动静就不再当作还在跑。
#: 与本体状态机一致，超过 6 小时无活动且无存活进程/tmux 连接即收敛降级，
#: 根治失联 agy/worker 跨期僵尸 running。
STALE_RUNNING_SECONDS = 6 * 60 * 60
#: tmux-hosted sessions (``tmux://...``) whose tmux session has exited past this
#: short grace window are disconnected and must not stay ``running``.
TMUX_DISCONNECT_GRACE_SECONDS = 300


def get_session_base_dir() -> Path:
    """Get session storage base directory

    Supports customization via environment variable FRAGO_SESSION_DIR.

    Returns:
        Session storage base directory path
    """
    custom_dir = os.environ.get("FRAGO_SESSION_DIR")
    if custom_dir:
        return Path(custom_dir).expanduser()
    return DEFAULT_SESSION_DIR


def get_projects_base_dir() -> Path:
    """Get the ~/.frago/projects base directory (Phase 1 domain layout).

    Honors ``FRAGO_PROJECTS_DIR`` env var for tests / overrides.
    """
    custom_dir = os.environ.get("FRAGO_PROJECTS_DIR")
    if custom_dir:
        return Path(custom_dir).expanduser()
    return DEFAULT_PROJECTS_DIR


def _domain_session_dir(domain: str, session_id: str) -> Path:
    """Compute the new domain-scoped session directory."""
    return get_projects_base_dir() / domain / session_id


# ============================================================
# 目录级会话判定
# ============================================================


def _raw_jsonl_path(session_dir: Path) -> Path | None:
    """目录里的原文副本。没有、或是空文件，都返回 None。"""
    path = session_dir / RAW_FILENAME
    try:
        if path.is_file() and path.stat().st_size > 0:
            return path
    except OSError:
        return None
    return None


def _session_mtime(session_dir: Path | str) -> float | None:
    """这场会话「最后动过」的时刻：metadata.json 与非空 raw.jsonl 里新的那个。

    两个文件都不存在（或只有 0 字节的 raw.jsonl）时返回 None，同时承担「目录里
    有没有会话内容」的判据，省掉外层先 exists() 再 stat() 的重复系统调用。
    """
    base = str(session_dir)
    newest: float | None = None
    with contextlib.suppress(OSError):
        newest = os.stat(f"{base}/metadata.json").st_mtime
    with contextlib.suppress(OSError):
        st = os.stat(f"{base}/{RAW_FILENAME}")
        if st.st_size > 0 and (newest is None or st.st_mtime > newest):
            newest = st.st_mtime
    return newest


#: 找「这场会话什么时候开始」时，最多读原文开头这么多字节。起始时刻总在前几行；
#: 一条工具结果能到几万字符，读整份原文只为拿开头一点，等于把代价按文件大小放大。
_CREATED_SCAN_BYTES = 256 * 1024


def _epoch_from_iso(value: Any) -> float | None:
    """ISO 时刻字符串 → epoch 秒。认不出返回 None。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError, OSError, OverflowError):
        return None


def _epoch_from_number(value: Any) -> float | None:
    """数值时刻 → epoch 秒。大于 1e12 的按毫秒读（opencode 存的就是毫秒）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value) / 1000.0 if value > 1e12 else float(value)


def _record_created_epoch(record: dict[str, Any]) -> float | None:
    """一条原文记录里承载「这一刻」的字段。各家形状不同，按同一优先级读。

    - claude / codex / coreagent：``timestamp``（ISO）
    - agy：``created_at``（ISO）
    - opencode：``time.created`` 或 ``created``（毫秒）
    """
    for key in ("timestamp", "created_at"):
        epoch = _epoch_from_iso(record.get(key))
        if epoch is not None:
            return epoch
    time_field = record.get("time")
    if isinstance(time_field, dict):
        epoch = _epoch_from_number(time_field.get("created"))
        if epoch is not None:
            return epoch
    return _epoch_from_number(record.get("created"))


def _raw_created_epoch(raw_path: Path) -> float | None:
    """原文副本里第一条带时刻的记录。读不动、或开头一段没有时刻，返回 None。

    只扫开头一段，不逐行读完整场会话。开头那几条即使全是簿记记录，带时刻的记录
    也落在很近的位置；真没有就交给文件时刻兜底。
    """
    try:
        with open(raw_path, "rb") as fh:
            buf = fh.read(_CREATED_SCAN_BYTES)
    except OSError:
        return None
    for line in buf.splitlines():
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        epoch = _record_created_epoch(record)
        if epoch is not None:
            return epoch
    return None


def _session_created_epoch(
    session_dir: Path,
    *,
    raw_path: Path | None = None,
) -> float | None:
    """这场会话是什么时候开始的（epoch 秒）。

    优先级：原文首条带时刻的记录 → 文件创建时刻 → 文件修改时刻。原文里的时刻是
    会话自己的账；后两者只是兜底：不能因为开头一段读不出时刻就从清单里掉出去，也
    不能拿会随更新变化的修改时刻当创建时刻。有 metadata 的会话由 ``started_at``
    直接承载创建时刻，不走这里。
    """
    raw = raw_path if raw_path is not None else _raw_jsonl_path(session_dir)
    if raw is not None:
        epoch = _raw_created_epoch(raw)
        if epoch is not None:
            return epoch

    for name in ("metadata.json", RAW_FILENAME):
        path = session_dir / name
        try:
            stat = path.stat()
        except OSError:
            continue
        birth = getattr(stat, "st_birthtime", 0.0)
        if birth:
            return float(birth)
        return float(stat.st_mtime)
    return None


def _live_tmux_session_ids() -> set[str] | None:
    """Return active session IDs hosted in ``frago-agent-*`` tmux sessions.

    Returns ``None`` if tmux binary is unavailable/errored, or a ``set[str]``
    (possibly empty when tmux server is not running).
    """
    try:
        from frago.agent_driver.tmux_cmd import build_tmux_argv

        proc = subprocess.run(
            build_tmux_argv("list-sessions", "-F", "#{session_name}"),
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        stderr = (proc.stderr or "").lower()
        if "no server running" in stderr or "error connecting" in stderr or proc.returncode == 1:
            return set()
        return None
    live: set[str] = set()
    prefix = "frago-agent-"
    for line in (proc.stdout or "").splitlines():
        name = line.strip()
        if name.startswith(prefix) and len(name) > len(prefix):
            live.add(name[len(prefix) :])
    return live


def _live_coreagent_states() -> dict[str, bool]:
    """Read in-process CoreAgent runner states when already loaded (CLI stays zero-import-overhead)."""
    mod = sys.modules.get("frago.server.services.coreagent_runner")
    if mod is not None:
        fn = getattr(mod, "live_states", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                return dict(fn())
    return {}


def _load_ontology_index() -> dict[str, Any]:
    """Load SessionOntologyService records keyed by session_id (best-effort)."""
    try:
        from frago.session.service import get_default_session_service

        svc = get_default_session_service()
        return {rec.session_id: rec for rec in svc.list_sessions() if rec.session_id}
    except Exception:
        logger.debug("Failed to load session ontology index", exc_info=True)
        return {}


def _status_from_ontology_state(state: str) -> SessionStatus:
    mapping = {
        "queued": SessionStatus.QUEUED,
        "running": SessionStatus.RUNNING,
        "awaiting_input": SessionStatus.AWAITING_INPUT,
        "completed": SessionStatus.COMPLETED,
        "error": SessionStatus.ERROR,
        "cancelled": SessionStatus.CANCELLED,
    }
    return mapping.get(str(state or "").strip().lower(), SessionStatus.RUNNING)


#: 本体会话出身（`SessionOriginState`）→ 会话来源枚举的映射。两边是同构的一一对应；
#: 认不出的出身按 `UNKNOWN` 读，绝不猜成某一家的。
_SESSION_SOURCE_BY_ORIGIN: dict[str, SessionSource] = {
    "terminal": SessionSource.TERMINAL,
    "web": SessionSource.WEB,
    "worker": SessionSource.WORKER,
    "schedule": SessionSource.SCHEDULE,
    "channel": SessionSource.CHANNEL,
}


def _session_source_from_origin(raw_origin: Any) -> SessionSource:
    """本体会话出身 → 会话来源枚举。认不出的按 ``UNKNOWN``（老数据/判不出来）。"""
    key = str(raw_origin or "").strip().lower()
    return _SESSION_SOURCE_BY_ORIGIN.get(key, SessionSource.UNKNOWN)


def _agent_type_from_kernel_name(raw: str) -> AgentType:
    """内核名（本体 ``agent_kernel`` / 历史别名）→ ``AgentType``。"""
    low = str(raw or "").strip().lower()
    if low in {"claude", "claude-code"}:
        return AgentType.CLAUDE
    for member in AgentType:
        if member.value == low:
            return member
    return AgentType.CLAUDE


def _include_native_sessions() -> bool:
    """清单是否合并「本体索引 + 原生转录视图」这一层（与 ``list_sessions`` 共用一口径）。"""
    legacy_only = os.environ.get("FRAGO_SESSION_LIST_LEGACY_ARCHIVE_ONLY", "").strip() == "1"
    custom_dir_env = (os.environ.get("FRAGO_SESSION_DIR") or "").strip()
    return (not legacy_only) and (
        not custom_dir_env
        or os.environ.get("FRAGO_INCLUDE_NATIVE_IN_CUSTOM_DIR", "").strip() == "1"
    )


def _native_transcript_session_ids(agent_type: AgentType | None = None) -> set[str]:
    """没进本体索引的原生转录编号集合（AGY WAL 摘要库 + CoreAgent JSONL）。

    只读两家的清单，不解析正文；任何一家读不动就当它没会话，绝不让计数抛错。
    """
    ids: set[str] = set()
    if agent_type in (None, AgentType.AGY):
        with contextlib.suppress(Exception):
            from frago.session import agy_store

            for conv in agy_store.list_conversations():
                if conv.conversation_id:
                    ids.add(conv.conversation_id)
    if agent_type in (None, AgentType.COREAGENT):
        with contextlib.suppress(Exception):
            from frago.session import coreagent_store

            for path in coreagent_store.iter_session_files():
                if path.stem:
                    ids.add(path.stem)
    return ids


def _build_ontology_indexed_session(
    sid: str,
    onto_rec: Any,
    *,
    now: datetime,
    onto_map: dict[str, Any],
    live_tmux_ids: set[str] | None,
    core_alive: dict[str, bool] | None,
    probes: Any,
) -> MonitoredSession:
    """本体索引里的一条记录 → 一张会话卡（状态走同一套五态收口，不落盘回写）。"""
    a_type = _agent_type_from_kernel_name(getattr(onto_rec, "agent_kernel", "claude"))
    lc = str(getattr(onto_rec, "lifecycle_state", "completed") or "completed").lower()
    rec_status = _status_from_ontology_state(lc)
    raw_created = getattr(onto_rec, "created_at", None)
    raw_updated = getattr(onto_rec, "updated_at", None)
    created_ts = (
        _epoch_from_number(raw_created)
        or _epoch_from_iso(raw_created)
        or now.timestamp()
    )
    updated_ts = (
        _epoch_from_number(raw_updated)
        or _epoch_from_iso(raw_updated)
        or created_ts
    )
    candidate = MonitoredSession(
        session_id=sid,
        agent_type=a_type,
        source=_session_source_from_origin(getattr(onto_rec, "origin", None)),
        status=rec_status,
        project_path=str(getattr(onto_rec, "cwd", "") or ""),
        started_at=datetime.fromtimestamp(created_ts),
        last_activity=datetime.fromtimestamp(updated_ts),
        step_count=int(getattr(onto_rec, "step_count", 0) or 0),
        tool_call_count=int(getattr(onto_rec, "tool_calls", 0) or 0),
        source_file=str(getattr(onto_rec, "transcript_uri", "") or ""),
        name=str(getattr(onto_rec, "prompt_head", "") or "")[:100] or None,
    )
    candidate.status = _reconcile_monitored_status(
        candidate,
        now,
        onto_map=onto_map,
        live_tmux_ids=live_tmux_ids,
        core_alive=core_alive,
        probes=probes,
        persist_reconciliation=False,
    )
    return candidate


def _activity_idle_seconds(last_activity: datetime, now: datetime) -> float:
    current = now
    activity = last_activity
    if activity.tzinfo is not None and current.tzinfo is None:
        current = current.astimezone(activity.tzinfo)
    elif activity.tzinfo is None and current.tzinfo is not None:
        activity = activity.replace(tzinfo=current.tzinfo)
    try:
        return max(0.0, (current - activity).total_seconds())
    except (OverflowError, OSError):
        return 0.0


def _reconcile_monitored_status(
    session: MonitoredSession,
    now: datetime,
    *,
    onto_map: dict[str, Any] | None = None,
    live_tmux_ids: set[str] | None = None,
    core_alive: dict[str, bool] | None = None,
    probes: Any = None,
    persist_reconciliation: bool = False,
) -> SessionStatus:
    """Resolve authoritative session status through shared SessionOntologyService rules."""
    onto_rec = onto_map.get(session.session_id) if onto_map else None
    idle = _activity_idle_seconds(session.last_activity, now)
    is_tmux_hosted = str(session.source_file or "").startswith("tmux://")
    in_tmux = bool(live_tmux_ids is not None and session.session_id in live_tmux_ids)

    last_kind: str | None = None
    last_reply_s: float | None = None
    if session.status == SessionStatus.ERROR:
        last_kind = "error"
    elif session.status == SessionStatus.COMPLETED:
        last_kind = "agent.say"

    if session.agent_type == AgentType.COREAGENT and session.source_file:
        src_path = Path(str(session.source_file))
        if src_path.is_file():
            with contextlib.suppress(Exception):
                from frago.session import coreagent_store

                stats = coreagent_store.inspect_session_file(src_path, now=now)
                if stats is not None:
                    if stats.last_event_kind:
                        last_kind = stats.last_event_kind
                    if stats.last_reply_at is not None:
                        last_reply_s = stats.last_reply_at.timestamp()
    elif session.agent_type == AgentType.AGY and session.session_id:
        with contextlib.suppress(Exception):
            from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

            verdict = get_kernel_session_adapter("agy").probe_turn_completion(session.session_id)
            if verdict is not None and not getattr(verdict, "unknown", False):
                if getattr(verdict, "error", None):
                    last_kind = "error"
                elif verdict.done:
                    last_kind = "agent.say"
                else:
                    last_kind = "tool.call"

    # If caller hasn't probed runtime yet and session is managed, collect once cheaply
    eff_probes = probes
    if eff_probes is None and onto_rec is not None:
        with contextlib.suppress(Exception):
            from frago.session.service import collect_live_runtime_probes

            eff_probes = collect_live_runtime_probes(
                live_tmux_ids=live_tmux_ids,
                core_alive=core_alive,
                now_s=now.timestamp(),
            )

    from frago.session.service import (
        can_write_ontology_store,
        evaluate_session_liveness_and_state,
        get_default_session_service,
    )

    liveness_flag: bool | None = None
    if live_tmux_ids is not None and is_tmux_hosted:
        liveness_flag = in_tmux

    ev = evaluate_session_liveness_and_state(
        session_id=session.session_id,
        onto_rec=onto_rec,
        card_status=session.status.value,
        last_kind=last_kind,
        last_active_s=session.last_activity.timestamp(),
        last_reply_s=last_reply_s,
        in_tmux=in_tmux,
        liveness_flag=liveness_flag,
        core_alive=core_alive,
        probes=eff_probes,
        now_s=now.timestamp(),
        collapse_unmanaged_dead=bool(
            is_tmux_hosted and live_tmux_ids is not None and not in_tmux and idle > TMUX_DISCONNECT_GRACE_SECONDS
        ),
        has_unanswered_card=None,
    )

    if persist_reconciliation and ev.heal_target is not None:
        with contextlib.suppress(Exception):
            svc = get_default_session_service()
            if can_write_ontology_store(svc):
                svc.store.batch_reconcile_states(
                    [(session.session_id, ev.heal_target, ev.heal_summary, ev.heal_waiting_reason)]
                )

    if ev.lifecycle_state == "cancelled":
        return SessionStatus.CANCELLED
    if ev.ui_status == "error" or ev.lifecycle_state == "error":
        return SessionStatus.ERROR
    if ev.ui_status == "running" or ev.lifecycle_state == "running":
        return SessionStatus.RUNNING
    if ev.lifecycle_state in {"awaiting_input", "queued", "completed"}:
        return _status_from_ontology_state(ev.lifecycle_state)
    return _live_status(session.status, session.last_activity, now)


def _live_status(
    status: SessionStatus, last_activity: datetime, now: datetime | None = None
) -> SessionStatus:
    """把烂在 ``running`` 上的状态按最后活动时刻归位。

    监控进程没走到收尾就退出了（网页那几千条就是这么来的），metadata 里的 status 便
    永远停在 ``running``。写侧已经收不了尾，只能在读的时候判：``last_activity`` 超过
    :data:`STALE_RUNNING_SECONDS` 的，按已结束读。
    """
    if status != SessionStatus.RUNNING:
        return status
    current = now if now is not None else datetime.now()
    activity = last_activity
    # 两侧时区未必一致（老数据不带时区），对齐后再减，免得整体偏掉几个时区。
    if activity.tzinfo is not None and current.tzinfo is None:
        current = current.astimezone(activity.tzinfo)
    elif activity.tzinfo is None and current.tzinfo is not None:
        activity = activity.replace(tzinfo=current.tzinfo)

    try:
        idle = (current - activity).total_seconds()
    except (OverflowError, OSError):
        return SessionStatus.RUNNING

    if idle <= STALE_RUNNING_SECONDS:
        return SessionStatus.RUNNING
    return SessionStatus.COMPLETED


def _derive_session_from_raw(
    session_dir: Path,
    agent_type: AgentType,
    raw_path: Path,
    now: datetime | None = None,
    *,
    status_filter: SessionStatus | None = None,
    onto_rec: Any = None,
) -> MonitoredSession | None:
    """目录里只有原文副本、没有 ``metadata.json`` 时，就地派生一份最小元数据。

    这种目录是同步进来的「你自己跑的会话」——CLI 写了转录、镜像落在盘上，而 frago 的
    监控没参与过，所以没有 metadata。它在磁盘上明明存在，清单里不该缺席。
    """
    if agent_type == AgentType.COREAGENT:
        from frago.session import coreagent_store

        stats = coreagent_store.inspect_session_file(raw_path, now=now)
        if stats is None:
            return None
        resolved_status = stats.status
        if onto_rec is not None:
            onto_state = str(getattr(onto_rec, "lifecycle_state", "") or "").lower()
            if onto_state == "cancelled":
                resolved_status = SessionStatus.CANCELLED
            elif resolved_status not in (SessionStatus.ERROR, SessionStatus.RUNNING):
                if onto_state == "error":
                    onto_updated = float(getattr(onto_rec, "updated_at", 0) or 0)
                    if not (
                        resolved_status == SessionStatus.COMPLETED
                        and getattr(stats, "last_event_kind", None) in ("assistant_text", "turn_end")
                        and getattr(stats, "last_reply_at", None) is not None
                        and stats.last_reply_at.timestamp() > onto_updated + 5.0
                    ):
                        resolved_status = SessionStatus.ERROR
                elif onto_state in {"completed", "awaiting_input"}:
                    resolved_status = _status_from_ontology_state(onto_state)
            elif onto_state == "awaiting_input" and not getattr(stats, "has_transcript_error", False):
                resolved_status = SessionStatus.AWAITING_INPUT
        if status_filter is not None and resolved_status != status_filter:
            return None
        fallback_dt = stats.last_activity or datetime.now()
        return MonitoredSession(
            session_id=session_dir.name,
            agent_type=agent_type,
            project_path=stats.project_path,
            name=stats.name,
            source_file=str(raw_path),
            started_at=stats.started_at or fallback_dt,
            last_activity=fallback_dt,
            ended_at=stats.ended_at,
            status=resolved_status,
            step_count=stats.step_count,
            tool_call_count=stats.tool_call_count,
            source=SessionSource.UNKNOWN,
        )

    try:
        last_active = datetime.fromtimestamp(raw_path.stat().st_mtime)
    except OSError:
        return None
    live_status = _live_status(SessionStatus.RUNNING, last_active, now)
    if onto_rec is not None:
        onto_state = str(getattr(onto_rec, "lifecycle_state", "") or "").lower()
        if onto_state in {"error", "cancelled", "completed", "awaiting_input"}:
            onto_updated = float(getattr(onto_rec, "updated_at", 0) or 0)
            if not (
                live_status == SessionStatus.RUNNING
                and onto_state == "error"
                and last_active.timestamp() > onto_updated + 2.0
            ):
                live_status = _status_from_ontology_state(onto_state)
    if status_filter is not None and live_status != status_filter:
        # 状态已经对不上时直接放行，不必为一场会被筛掉的会话去读 256 KB 原文算创建时刻。
        return None
    # 起始时刻取原文第一条带时刻的记录，不取文件修改时刻：修改时刻会随着会话继续
    # 写盘而往前走，用它当创建时刻，这场会话每说一句话就会在清单里跳一次位。
    created_epoch = _session_created_epoch(session_dir, raw_path=raw_path)
    started_at = (
        last_active
        if created_epoch is None
        else datetime.fromtimestamp(created_epoch)
    )
    return MonitoredSession(
        session_id=session_dir.name,
        agent_type=agent_type,
        # 原文副本里读不出工作目录，也不值得为它把整份转录解析一遍。
        project_path="",
        name=None,
        source_file=str(raw_path),
        started_at=started_at,
        last_activity=last_active,
        status=live_status,
        step_count=0,
        tool_call_count=0,
        source=SessionSource.UNKNOWN,
    )


def _load_session_from_dir(
    session_dir: Path,
    now: datetime | None = None,
    *,
    status_filter: SessionStatus | None = None,
    onto_rec: Any = None,
) -> MonitoredSession | None:
    """一个会话目录 → 一条 ``MonitoredSession``。metadata 优先，没有就从原文副本派生。

    两个都没有（空目录）返回 None。
    """
    metadata_path = session_dir / "metadata.json"
    if metadata_path.exists():
        try:
            with open(metadata_path, encoding="utf-8") as f:
                data = json.load(f)
            return MonitoredSession.model_validate(data)
        except Exception as e:
            # metadata 坏了，但原文副本可能还在——那就退到派生，别因此把这场会话
            # 从清单里抹掉。
            logger.warning(f"Failed to read session {session_dir.name}: {e}")

    raw_path = _raw_jsonl_path(session_dir)
    if raw_path is None:
        return None
    try:
        agent_type = AgentType(session_dir.parent.name)
    except ValueError:
        # 认不出是哪一家，派生的卡片连 agent_type 都填不出来，不猜。
        return None
    return _derive_session_from_raw(
        session_dir,
        agent_type,
        raw_path,
        now,
        status_filter=status_filter,
        onto_rec=onto_rec,
    )


def is_managed_session(session_id: str, agent_type: AgentType) -> bool:
    """这场会话是不是 frago 自己管过（目录里有 metadata.json）。

    清理只对这类生效。读取侧的放宽（只认原文副本也算一场会话）不能让
    ``frago session clean`` 反过来去删同步进来的原文镜像。
    """
    return (get_session_dir(session_id, agent_type) / "metadata.json").exists()


# ============================================================
# Session Directory Management
# ============================================================


def get_session_dir(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    domain: str | None = None,
) -> Path:
    """Get session storage directory path.

    Phase 1 (run-as-domain-knowledge-base):
    - If ``domain`` is provided -> ``~/.frago/projects/{domain}/{session_id}/``
    - Otherwise -> legacy ``~/.frago/sessions/{agent_type}/{session_id}/`` (fallback)
    """
    if domain:
        return _domain_session_dir(domain, session_id)
    base_dir = get_session_base_dir()
    return base_dir / agent_type.value / session_id


def create_session_dir(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    domain: str | None = None,
) -> Path:
    """Create session storage directory."""
    session_dir = get_session_dir(session_id, agent_type, domain)
    session_dir.mkdir(parents=True, exist_ok=True)
    logger.debug(f"Created session directory: {session_dir}")
    return session_dir


def _scan_domain_session_dir(session_id: str) -> Path | None:
    """Scan ~/.frago/projects/*/{session_id}/ to find a domain-scoped session.

    Returns the path of the first match, or None.
    """
    projects_dir = get_projects_base_dir()
    if not projects_dir.exists():
        return None
    for domain_dir in projects_dir.iterdir():
        if not domain_dir.is_dir() or domain_dir.name.startswith("_"):
            continue
        candidate = domain_dir / session_id
        if candidate.is_dir() and (candidate / "metadata.json").exists():
            return candidate
    return None


# ============================================================
# metadata.json Read/Write
# ============================================================


def write_metadata(session: MonitoredSession) -> Path:
    """Write session metadata.

    Phase 1: when ``session.domain`` is set, write under
    ``~/.frago/projects/{domain}/{session_id}/``; otherwise fall back to the
    legacy ``~/.frago/sessions/{agent_type}/{session_id}/`` path.
    """
    session_dir = create_session_dir(
        session.session_id, session.agent_type, domain=session.domain
    )
    metadata_path = session_dir / "metadata.json"

    from frago.file_guard import atomic_write_text

    data = session.model_dump(mode="json")

    atomic_write_text(
        metadata_path,
        json.dumps(data, ensure_ascii=False, indent=2),
        save_lkg=False,
    )

    logger.debug(f"Wrote metadata: {metadata_path}")
    return metadata_path


def read_metadata(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    domain: str | None = None,
) -> MonitoredSession | None:
    """Read session metadata.

    Resolution order:
    1. If ``domain`` is provided -> read directly from the domain path.
    2. Otherwise scan ``~/.frago/projects/*/{session_id}/metadata.json``
       (Phase 1 new layout).
    3. Fall back to the legacy ``~/.frago/sessions/{agent_type}/{session_id}/``
       path; 那个目录里只有 ``raw.jsonl`` 时，就地派生一份最小元数据。

    **状态按盘上原样返回，不做「还活着吗」的归位。**问那个问题的是清单那几条路
    （:func:`list_sessions` / :func:`find_session_by_prefix`）；这里返回的对象会被写
    路径拿去判断「这场会话存不存在」，把一场久未活动、正被续接的会话读成已结束，
    会被原样写回盘上。
    """
    metadata_path: Path | None = None

    if domain:
        metadata_path = _domain_session_dir(domain, session_id) / "metadata.json"
        if not metadata_path.exists():
            return None
    else:
        # Try new domain-scoped layout first.
        candidate = _scan_domain_session_dir(session_id)
        if candidate is not None:
            metadata_path = candidate / "metadata.json"
        else:
            # Fall back to legacy path.
            legacy_dir = get_session_base_dir() / agent_type.value / session_id
            legacy_path = legacy_dir / "metadata.json"
            if legacy_path.exists():
                metadata_path = legacy_path
            else:
                # 只有原文副本的会话（同步进来、frago 没监控过）也要能打开。
                raw_path = _raw_jsonl_path(legacy_dir)
                if raw_path is not None:
                    return _derive_session_from_raw(legacy_dir, agent_type, raw_path)

    if metadata_path is None or not metadata_path.exists():
        return None

    try:
        with open(metadata_path, encoding="utf-8") as f:
            data = json.load(f)
        return MonitoredSession.model_validate(data)
    except Exception as e:
        logger.warning(f"Failed to read metadata: {e}")
        return None


def update_metadata(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    **updates: Any,
) -> MonitoredSession | None:
    """Update session metadata

    Args:
        session_id: Session ID
        agent_type: Agent type
        **updates: Fields to update

    Returns:
        Updated monitored session object
    """
    session = read_metadata(session_id, agent_type)
    if not session:
        return None

    # Update fields
    for key, value in updates.items():
        if hasattr(session, key):
            setattr(session, key, value)

    write_metadata(session)
    return session


# ============================================================
# steps.jsonl Append Write
# ============================================================


def append_step(
    step: SessionStep,
    agent_type: AgentType = AgentType.CLAUDE,
    domain: str | None = None,
) -> Path:
    """Append write step record.

    When ``domain`` is provided, writes under the new domain-scoped layout.
    Otherwise falls back to the legacy session path (or auto-detects an
    existing domain-scoped session).
    """
    session_dir = _resolve_existing_or_legacy_dir(step.session_id, agent_type, domain)
    session_dir.mkdir(parents=True, exist_ok=True)
    steps_path = session_dir / "steps.jsonl"

    data = step.model_dump(mode="json")
    line = json.dumps(data, ensure_ascii=False)

    with open(steps_path, "a", encoding="utf-8") as f:
        f.write(line + "\n")

    logger.debug(f"Appended step {step.step_id}: {steps_path}")
    return steps_path


def _resolve_existing_or_legacy_dir(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    domain: str | None = None,
) -> Path:
    """Resolve a session directory, preferring the new domain layout.

    1. If ``domain`` is given -> ``~/.frago/projects/{domain}/{session_id}/``.
    2. Otherwise scan for an existing domain-scoped dir.
    3. Fall back to the legacy ``~/.frago/sessions/{agent_type}/{session_id}/``.
    """
    if domain:
        return _domain_session_dir(domain, session_id)
    candidate = _scan_domain_session_dir(session_id)
    if candidate is not None:
        return candidate
    return get_session_base_dir() / agent_type.value / session_id


def read_steps(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    domain: str | None = None,
) -> list[SessionStep]:
    """Read all step records."""
    session_dir = _resolve_existing_or_legacy_dir(session_id, agent_type, domain)
    steps_path = session_dir / "steps.jsonl"

    if not steps_path.exists():
        if agent_type == AgentType.COREAGENT:
            raw_path = _raw_jsonl_path(session_dir)
            if raw_path is not None:
                from frago.session.parser import IncrementalParser, record_to_step

                derived: list[SessionStep] = []
                parser = IncrementalParser(raw_path)
                parser._session_id = session_id
                for record in parser.parse_new_records():
                    step, _ = record_to_step(record, len(derived) + 1)
                    if step is not None:
                        derived.append(step)
                return derived
        return []

    steps = []
    try:
        with open(steps_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    data = json.loads(line)
                    steps.append(SessionStep.model_validate(data))
    except Exception as e:
        logger.warning(f"Failed to read step records: {e}")

    return steps


# ============================================================
# summary.json Generation
# ============================================================


def generate_summary(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    tool_calls: list[ToolCallRecord] | None = None,
    domain: str | None = None,
) -> SessionSummary | None:
    """Generate session summary

    Args:
        session_id: Session ID
        agent_type: Agent type
        tool_calls: Tool call record list (optional, for statistics)

    Returns:
        Session summary object
    """
    session = read_metadata(session_id, agent_type, domain=domain)
    if not session:
        return None
    effective_domain = domain or session.domain

    steps = read_steps(session_id, agent_type, domain=effective_domain)

    # Count messages
    user_count = sum(1 for s in steps if s.type == StepType.USER_MESSAGE)
    assistant_count = sum(1 for s in steps if s.type == StepType.ASSISTANT_MESSAGE)

    # Count tool calls
    tool_call_count = 0
    tool_success_count = 0
    tool_error_count = 0
    tool_usage: Counter = Counter()

    if tool_calls:
        for tc in tool_calls:
            tool_call_count += 1
            tool_usage[tc.tool_name] += 1
            if tc.status == ToolCallStatus.SUCCESS:
                tool_success_count += 1
            elif tc.status == ToolCallStatus.ERROR:
                tool_error_count += 1
    else:
        # Estimate from steps
        tool_call_count = sum(1 for s in steps if s.type == StepType.TOOL_CALL)

    # Calculate most used tools
    most_used = [
        ToolUsageStats(tool_name=name, count=count)
        for name, count in tool_usage.most_common(5)
    ]

    # Calculate duration (ensure non-negative, as timestamps in file may not be strictly ordered).
    # Normalize tz first: file timestamps can be a mix of naive and aware, and
    # subtracting across the two raises "can't subtract offset-naive and
    # offset-aware datetimes" — surfaced as the dashboard's recurring
    # "Failed to compute recent tasks" error every poll.
    def _naive(dt: datetime) -> datetime:
        return dt.replace(tzinfo=None) if dt.tzinfo else dt

    if session.started_at and session.ended_at:
        delta = _naive(session.ended_at) - _naive(session.started_at)
        total_duration_ms = max(0, int(delta.total_seconds() * 1000))
    elif session.started_at and session.last_activity:
        delta = _naive(session.last_activity) - _naive(session.started_at)
        total_duration_ms = max(0, int(delta.total_seconds() * 1000))
    else:
        total_duration_ms = 0

    summary = SessionSummary(
        session_id=session_id,
        total_duration_ms=total_duration_ms,
        user_message_count=user_count,
        assistant_message_count=assistant_count,
        tool_call_count=tool_call_count,
        tool_success_count=tool_success_count,
        tool_error_count=tool_error_count,
        most_used_tools=most_used,
        final_status=session.status,
    )

    return summary


def write_summary(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    tool_calls: list[ToolCallRecord] | None = None,
    domain: str | None = None,
) -> Path | None:
    """Generate and write session summary.

    Phase 1: also produces a sibling ``summary.md`` (human-readable) when
    ``summary.json`` is written.
    """
    summary = generate_summary(session_id, agent_type, tool_calls, domain=domain)
    if not summary:
        return None

    # Resolve domain (explicit arg > metadata.domain) for storage path.
    if domain is None:
        existing = read_metadata(session_id, agent_type)
        domain = existing.domain if existing else None

    session_dir = _resolve_existing_or_legacy_dir(session_id, agent_type, domain)
    session_dir.mkdir(parents=True, exist_ok=True)
    summary_path = session_dir / "summary.json"

    from frago.file_guard import atomic_write_text

    data = summary.model_dump(mode="json")

    atomic_write_text(
        summary_path,
        json.dumps(data, ensure_ascii=False, indent=2),
        save_lkg=False,
    )

    logger.debug(f"Wrote summary: {summary_path}")

    # Best-effort: also produce summary.md.
    try:
        write_summary_md(session_id, agent_type, summary=summary, domain=domain)
    except Exception as e:
        logger.warning(f"Failed to write summary.md: {e}")

    return summary_path


def write_summary_md(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    summary: SessionSummary | None = None,
    domain: str | None = None,
) -> Path | None:
    """Render the session summary as human-readable markdown.

    Args:
        session_id: session identifier
        agent_type: agent type
        summary: pre-computed summary (skips a re-read when supplied)
        domain: explicit domain (overrides metadata)

    Returns:
        Path to the written ``summary.md`` (None on failure / missing data).
    """
    if summary is None:
        summary = generate_summary(session_id, agent_type, domain=domain)
    if summary is None:
        return None

    if domain is None:
        existing = read_metadata(session_id, agent_type)
        domain = existing.domain if existing else None

    session_dir = _resolve_existing_or_legacy_dir(session_id, agent_type, domain)
    session_dir.mkdir(parents=True, exist_ok=True)
    md_path = session_dir / "summary.md"

    most_used_str = (
        ", ".join(f"{t.tool_name}×{t.count}" for t in summary.most_used_tools)
        if summary.most_used_tools
        else "(none)"
    )

    lines = [
        f"# Session {session_id}",
        f"- Status: {summary.final_status.value if hasattr(summary.final_status, 'value') else summary.final_status}",
        f"- Duration: {summary.total_duration_ms} ms",
        f"- Messages: user={summary.user_message_count}, assistant={summary.assistant_message_count}",
        f"- Tool calls: {summary.tool_call_count} (success={summary.tool_success_count}, error={summary.tool_error_count})",
        f"- Most used tools: {most_used_str}",
        "",
    ]
    md_path.write_text("\n".join(lines), encoding="utf-8")
    logger.debug(f"Wrote summary.md: {md_path}")
    return md_path


def read_summary(
    session_id: str, agent_type: AgentType = AgentType.CLAUDE
) -> SessionSummary | None:
    """Read session summary

    Args:
        session_id: Session ID
        agent_type: Agent type

    Returns:
        Session summary object
    """
    session_dir = get_session_dir(session_id, agent_type)
    summary_path = session_dir / "summary.json"

    if not summary_path.exists():
        return None

    try:
        with open(summary_path, encoding="utf-8") as f:
            data = json.load(f)
        return SessionSummary.model_validate(data)
    except Exception as e:
        logger.warning(f"Failed to read summary: {e}")
        return None


# ============================================================
# Session List Queries
# ============================================================

# Threshold for switching to streaming pagination (100KB)
_STREAMING_THRESHOLD_BYTES = 100 * 1024


def _count_jsonl_lines(file_path: Path) -> int:
    """Count non-empty lines in JSONL file without loading into memory.

    Args:
        file_path: Path to JSONL file

    Returns:
        Number of non-empty lines
    """
    count = 0
    try:
        with open(file_path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    count += 1
    except Exception:
        pass
    return count


def read_steps_paginated(
    session_id: str,
    agent_type: AgentType = AgentType.CLAUDE,
    limit: int = 50,
    offset: int = 0,
    from_end: bool = False,
) -> dict[str, Any]:
    """Read session steps with pagination.

    For small files (<100KB), loads entire file (fast enough).
    For large files, uses streaming to avoid O(file_size) memory usage.

    Args:
        session_id: Session ID
        agent_type: Agent type
        limit: Page size (default 50, max 10000)
        offset: Offset
        from_end: If True, read from end (newest first). offset=0 means latest N steps.

    Returns:
        Dictionary containing steps, total, offset, limit, has_more
    """
    # Parameter validation
    limit = max(1, min(10000, limit))
    offset = max(0, offset)

    session_dir = get_session_dir(session_id, agent_type)
    steps_path = session_dir / "steps.jsonl"

    if not steps_path.exists():
        return {
            "steps": [],
            "total": 0,
            "offset": offset,
            "limit": limit,
            "has_more": False,
        }

    # Check file size to decide strategy
    try:
        file_size = steps_path.stat().st_size
    except OSError:
        file_size = 0

    # Small files: use in-memory loading (fast enough, simpler)
    if file_size < _STREAMING_THRESHOLD_BYTES:
        all_steps = read_steps(session_id, agent_type)
        total = len(all_steps)

        if from_end:
            start = max(0, total - offset - limit)
            end = total - offset
            steps = all_steps[start:end]
            steps.reverse()
            return {
                "steps": steps,
                "total": total,
                "offset": offset,
                "limit": limit,
                "has_more": start > 0,
            }
        else:
            return {
                "steps": all_steps[offset : offset + limit],
                "total": total,
                "offset": offset,
                "limit": limit,
                "has_more": offset + limit < total,
            }

    # Large files: streaming pagination
    total = _count_jsonl_lines(steps_path)

    if from_end:
        # Calculate range from end
        start_line = max(0, total - offset - limit)
        end_line = total - offset
    else:
        start_line = offset
        end_line = min(offset + limit, total)

    steps: list[SessionStep] = []
    try:
        with open(steps_path, encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i >= end_line:
                    break
                if i >= start_line:
                    line = line.strip()
                    if line:
                        data = json.loads(line)
                        steps.append(SessionStep.model_validate(data))
    except Exception as e:
        logger.warning(f"Failed to read steps with streaming pagination: {e}")

    if from_end:
        steps.reverse()
        has_more = start_line > 0
    else:
        has_more = end_line < total

    return {
        "steps": steps,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
    }


def count_sessions(
    agent_type: AgentType | None = None,
    status: SessionStatus | None = None,
) -> int:
    """Count sessions

    Args:
        agent_type: Filter by specific Agent type, None for all
        status: Filter by specific status

    Returns:
        Session count
    """
    base_dir = get_session_base_dir()

    count = 0
    counted_ids: set[str] = set()

    # Determine agent directories to search —— 归档目录整体不存在时不清零返回，
    # 下方 Top-1 直读合并层（本体索引 + 原生转录视图）仍会把盘上的会话数出来。
    if base_dir.exists():
        if agent_type:
            agent_dirs = [base_dir / agent_type.value]
        else:
            agent_dirs = [d for d in base_dir.iterdir() if d.is_dir()]
    else:
        agent_dirs = []

    now = datetime.now()
    onto_map = _load_ontology_index()
    live_tmux_ids = _live_tmux_session_ids() if status else None
    core_alive = _live_coreagent_states() if status else None
    probes = None
    if status:
        with contextlib.suppress(Exception):
            from frago.session.service import collect_live_runtime_probes

            probes = collect_live_runtime_probes(
                live_tmux_ids=live_tmux_ids,
                core_alive=core_alive,
                now_s=now.timestamp(),
            )
    running_cutoff = (
        now.timestamp() - STALE_RUNNING_SECONDS
        if status == SessionStatus.RUNNING
        else None
    )
    for agent_dir in agent_dirs:
        if not agent_dir.is_dir():
            continue

        with os.scandir(agent_dir) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                mtime = _session_mtime(entry.path)
                if mtime is None:
                    continue

                if not status:
                    count += 1
                    counted_ids.add(entry.name)
                    continue

                if running_cutoff is not None and mtime < running_cutoff:
                    continue

                effective_filter = (
                    None
                    if (status is not None and entry.name in onto_map)
                    else status
                )
                session = _load_session_from_dir(
                    Path(entry.path),
                    now,
                    status_filter=effective_filter,
                )
                if session is None:
                    continue
                # 状态判据必须与 list_sessions 同一套，走 SessionOntologyService 五态收口。
                session_status = _reconcile_monitored_status(
                    session,
                    now,
                    onto_map=onto_map,
                    live_tmux_ids=live_tmux_ids,
                    core_alive=core_alive,
                    probes=probes,
                    persist_reconciliation=False,
                )
                if session_status != status:
                    continue

                count += 1
                counted_ids.add(entry.name)

    if not _include_native_sessions():
        return count

    # 归档目录里没落地、只在本体索引里记着的会话（空归档目录 / 原生会话尚未镜像）
    # 必须一并计入，否则「清单看得见、总数却少一场」两边对不上。
    for sid, onto_rec in onto_map.items():
        if sid in counted_ids:
            continue
        candidate = _build_ontology_indexed_session(
            sid,
            onto_rec,
            now=now,
            onto_map=onto_map,
            live_tmux_ids=live_tmux_ids,
            core_alive=core_alive,
            probes=probes,
        )
        if agent_type is not None and candidate.agent_type != agent_type:
            continue
        if status is not None and candidate.status != status:
            continue
        counted_ids.add(sid)
        count += 1

    # 本体索引也没收下的原生转录（CoreAgent / AGY）按编号去重补计入。
    # 只在不带状态筛选时补：带状态筛选要逐份读原文判生死，代价太高，交回
    # `list_sessions` 的实时视图去判。
    if status is None:
        for sid in _native_transcript_session_ids(agent_type):
            if sid in counted_ids:
                continue
            counted_ids.add(sid)
            count += 1

    return count


def list_sessions(
    agent_type: AgentType | None = None,
    limit: int = 20,
    status: SessionStatus | None = None,
) -> list[MonitoredSession]:
    """List sessions

    Args:
        agent_type: Filter by specific Agent type, None for all
        limit: Return count limit
        status: Filter by specific status

    Returns:
        Session list, sorted by session start time descending. The start time is
        fixed when the session is created; later activity never changes it.
    """
    base_dir = get_session_base_dir()

    if limit <= 0:
        return []

    # Determine agent directories to search
    # 归档目录整体不存在（全新机器、从未同步过归档）时不早退：下方 Top-1 直读合并层
    # （本体索引 + 原生转录视图）照样能把盘上的会话列出来。
    if base_dir.exists():
        if agent_type:
            agent_dirs = [base_dir / agent_type.value]
        else:
            agent_dirs = [d for d in base_dir.iterdir() if d.is_dir()]
    else:
        agent_dirs = []

    now = datetime.now()
    onto_map = _load_ontology_index()
    live_tmux_ids = _live_tmux_session_ids()
    core_alive = _live_coreagent_states()
    probes = None
    with contextlib.suppress(Exception):
        from frago.session.service import collect_live_runtime_probes

        probes = collect_live_runtime_probes(
            live_tmux_ids=live_tmux_ids,
            core_alive=core_alive,
            now_s=now.timestamp(),
        )
    # 只找 running 时，最后文件修改时刻早于 STALE_RUNNING_SECONDS 的目录不可能是
    # running——直接挡在候选集外，避免由于在跑会话少于 limit 而触发全量翻倍重扫。
    running_cutoff = (
        now.timestamp() - STALE_RUNNING_SECONDS
        if status == SessionStatus.RUNNING
        else None
    )

    # Phase 1: Collect (session_dir, mtime) pairs. 目录里有内容就算一场会话——原文副本
    # （同步进来的、frago 没监控过的会话）或 metadata 二者有其一即可。mtime 取两份文件
    # 里新的那个，粗筛时才不会漏掉刚写过原文的会话。
    candidates: list[tuple[float, Path]] = []
    stale_onto_heals: list[tuple[str, str, str | None]] = []
    for agent_dir in agent_dirs:
        if not agent_dir.is_dir():
            continue

        with os.scandir(agent_dir) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                mtime = _session_mtime(entry.path)
                if mtime is None:
                    continue
                if running_cutoff is not None and mtime < running_cutoff:
                    onto_rec = onto_map.get(entry.name)
                    physically_up = (
                        (live_tmux_ids is not None and entry.name in live_tmux_ids)
                        or (core_alive is not None and entry.name in core_alive)
                        or (
                            probes is not None
                            and (
                                entry.name in probes.live_drive_pids
                                or entry.name in probes.live_core_markers
                                or entry.name in probes.live_dispatch_targets
                            )
                        )
                    )
                    if (
                        onto_rec is not None
                        and str(getattr(onto_rec, "lifecycle_state", "") or "").lower()
                        in {"running", "queued"}
                        and not physically_up
                    ):
                        stale_onto_heals.append((entry.name, "completed", None))
                    continue
                candidates.append((mtime, Path(entry.path)))
    if stale_onto_heals:
        with contextlib.suppress(Exception):
            from frago.session.service import can_write_ontology_store, get_default_session_service

            svc = get_default_session_service()
            if can_write_ontology_store(svc):
                svc.store.batch_reconcile_states(stale_onto_heals)

    # Phase 2: mtime 只是「创建时刻的上界」——文件只会在会话开始之后才存在、才被写。
    # 先按 mtime 取一个窗口，窗口内读准创建时刻；窗口外每一场都满足
    # creation <= mtime <= 窗口下界，所以当窗口内第 limit 名（按创建时刻）严格新于
    # 窗口下界时，窗口外不可能翻盘。不成立就把窗口翻倍，直到结论不再变化。
    # 常规情况只读几十份 metadata，而不是把一万多场会话全部读一遍。
    candidates.sort(key=lambda x: x[0], reverse=True)

    def _created_epoch(session: MonitoredSession) -> float:
        """排序用的创建时刻。naive 时刻按本地时区读回 epoch——它们本来就是本地写下的。"""
        return session.started_at.timestamp()

    sessions: list[MonitoredSession] = []
    scanned = 0

    def _extend_to(target: int) -> None:
        nonlocal scanned
        for _mtime, session_dir in candidates[scanned:target]:
            onto_rec = onto_map.get(session_dir.name)
            effective_filter = (
                None
                if (status is not None and onto_rec is not None)
                else status
            )
            if onto_rec is not None:
                session = _load_session_from_dir(
                    session_dir,
                    now,
                    status_filter=effective_filter,
                    onto_rec=onto_rec,
                )
            else:
                session = _load_session_from_dir(
                    session_dir,
                    now,
                    status_filter=effective_filter,
                )
            if session is None:
                continue

            # 统一走本体五态收口（失联 tmux / 60s 已交卷 / 300s 断连 / >6h 僵尸收敛 + error 不折叠）。
            session.status = _reconcile_monitored_status(
                session,
                now,
                onto_map=onto_map,
                live_tmux_ids=live_tmux_ids,
                core_alive=core_alive,
                probes=probes,
                persist_reconciliation=True,
            )
            if status and session.status != status:
                continue

            sessions.append(session)

        scanned = target
        # 同刻时按会话编号定序，让同一份数据两次调用的结果一致。
        sessions.sort(key=lambda s: (_created_epoch(s), s.session_id), reverse=True)

    pool_size = min(max(limit * 5, 50), len(candidates))
    _extend_to(pool_size)
    while True:
        if len(sessions) < limit and pool_size < len(candidates):
            pool_size = min(pool_size * 2, len(candidates))
            _extend_to(pool_size)
            continue
        if pool_size >= len(candidates):
            break
        cutoff = candidates[pool_size][0]
        if _created_epoch(sessions[limit - 1]) > cutoff:
            break
        pool_size = min(pool_size * 2, len(candidates))
        _extend_to(pool_size)

    # Top-1 实时读层归一化（PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1）：
    # 合并 session-ontology.db 主索引 + 轻量原生视图（agy WAL 摘要库 / coreagent / claude / codex / opencode）
    # 与 ~/.frago/sessions/ 冷档案，按 session_id 去重；设 FRAGO_SESSION_LIST_LEGACY_ARCHIVE_ONLY=1 可秒级回滚。
    include_native = _include_native_sessions()
    if include_native:
        merged_by_id: dict[str, MonitoredSession] = {s.session_id: s for s in sessions}

        # 1) 合并 session-ontology.db 主索引记录（零扫盘）
        for sid, onto_rec in onto_map.items():
            if sid in merged_by_id:
                continue
            candidate = _build_ontology_indexed_session(
                sid,
                onto_rec,
                now=now,
                onto_map=onto_map,
                live_tmux_ids=live_tmux_ids,
                core_alive=core_alive,
                probes=probes,
            )
            if agent_type is not None and candidate.agent_type != agent_type:
                continue
            if status is not None and candidate.status != status:
                continue
            merged_by_id[sid] = candidate

        # 2) 轻量原生视图兜底（agy WAL conversation_summaries.db / coreagent 原生转录）
        native_limit = max(limit * 3, 50)
        with contextlib.suppress(Exception):
            from frago.session import agy_store

            if agent_type in (None, AgentType.AGY):
                for conv in agy_store.list_conversations()[:native_limit]:
                    cid = conv.conversation_id
                    if not cid or cid in merged_by_id:
                        continue
                    mod_ts = float(conv.last_modified or conv.last_user_input or 0.0)
                    if mod_ts <= 0:
                        continue
                    cand_status = SessionStatus.RUNNING if (live_tmux_ids and cid in live_tmux_ids) else SessionStatus.COMPLETED
                    if status is not None and cand_status != status:
                        continue
                    merged_by_id[cid] = MonitoredSession(
                        session_id=cid,
                        agent_type=AgentType.AGY,
                        source=SessionSource.UNKNOWN,
                        status=cand_status,
                        project_path=str(conv.workspace or ""),
                        started_at=datetime.fromtimestamp(mod_ts),
                        last_activity=datetime.fromtimestamp(mod_ts),
                        step_count=0,
                        tool_call_count=0,
                        source_file="",
                        name=str(conv.title or conv.preview or "")[:100] or None,
                    )

        # 3) CoreAgent 原生转录兜底：还没镜像进本体索引的 core_*.jsonl 也要出现在清单里
        with contextlib.suppress(Exception):
            from frago.session import coreagent_store

            if agent_type in (None, AgentType.COREAGENT):
                for rec_path in coreagent_store.iter_session_files()[:native_limit]:
                    cid = rec_path.stem
                    if not cid or cid in merged_by_id:
                        continue
                    stats = coreagent_store.inspect_session_file(rec_path, now=now)
                    if stats is None:
                        continue
                    fallback_dt = stats.last_activity or stats.started_at or now
                    candidate = MonitoredSession(
                        session_id=cid,
                        agent_type=AgentType.COREAGENT,
                        source=SessionSource.UNKNOWN,
                        status=stats.status,
                        project_path=stats.project_path,
                        started_at=stats.started_at or fallback_dt,
                        last_activity=fallback_dt,
                        ended_at=stats.ended_at,
                        step_count=stats.step_count,
                        tool_call_count=stats.tool_call_count,
                        source_file=str(rec_path),
                        name=stats.name,
                    )
                    candidate.status = _reconcile_monitored_status(
                        candidate,
                        now,
                        onto_map=onto_map,
                        live_tmux_ids=live_tmux_ids,
                        core_alive=core_alive,
                        probes=probes,
                        persist_reconciliation=False,
                    )
                    if status is not None and candidate.status != status:
                        continue
                    merged_by_id[cid] = candidate

        sessions = sorted(
            merged_by_id.values(),
            key=lambda s: (_created_epoch(s), s.session_id),
            reverse=True,
        )

    return sessions[:limit]


def find_session_by_prefix(
    prefix: str, agent_type: AgentType = AgentType.CLAUDE
) -> MonitoredSession | None:
    """按会话 id 前缀找一场会话。

    先当完整 id 直接开；开不到就按目录名前缀扫那一家的目录。**不走
    :func:`list_sessions` 再筛**——那条路只加载最近的一批，一场很久没动过的会话
    明明在盘上，却会因为没有排进窗口而报「找不到」。
    """
    now = datetime.now()
    onto_map = _load_ontology_index()
    live_tmux_ids = _live_tmux_session_ids()
    core_alive = _live_coreagent_states()
    probes = None
    with contextlib.suppress(Exception):
        from frago.session.service import collect_live_runtime_probes

        probes = collect_live_runtime_probes(
            live_tmux_ids=live_tmux_ids,
            core_alive=core_alive,
            now_s=now.timestamp(),
        )
    session = read_metadata(prefix, agent_type)
    if session is not None:
        session.status = _reconcile_monitored_status(
            session,
            now,
            onto_map=onto_map,
            live_tmux_ids=live_tmux_ids,
            core_alive=core_alive,
            probes=probes,
            persist_reconciliation=True,
        )
        return session

    if not prefix:
        return None

    agent_dir = get_session_base_dir() / agent_type.value
    if not agent_dir.is_dir():
        return None

    for session_dir in sorted(agent_dir.iterdir()):
        if not session_dir.is_dir() or not session_dir.name.startswith(prefix):
            continue
        onto_rec = onto_map.get(session_dir.name)
        if onto_rec is not None:
            session = _load_session_from_dir(
                session_dir,
                now,
                onto_rec=onto_rec,
            )
        else:
            session = _load_session_from_dir(session_dir, now)
        if session is None:
            continue
        session.status = _reconcile_monitored_status(
            session,
            now,
            onto_map=onto_map,
            live_tmux_ids=live_tmux_ids,
            core_alive=core_alive,
            probes=probes,
            persist_reconciliation=True,
        )
        return session

    return None


def get_session_data(
    session_id: str, agent_type: AgentType = AgentType.CLAUDE
) -> dict[str, Any] | None:
    """Get complete session data

    Args:
        session_id: Session ID
        agent_type: Agent type

    Returns:
        Dictionary containing metadata, steps, summary
    """
    session = read_metadata(session_id, agent_type)
    if not session:
        return None

    return {
        "metadata": session,
        "steps": read_steps(session_id, agent_type),
        "summary": read_summary(session_id, agent_type),
    }


def delete_session(
    session_id: str, agent_type: AgentType = AgentType.CLAUDE
) -> bool:
    """Delete session data

    Args:
        session_id: Session ID
        agent_type: Agent type

    Returns:
        Whether deletion was successful
    """
    import shutil

    session_dir = get_session_dir(session_id, agent_type)

    if not session_dir.exists():
        return False

    try:
        shutil.rmtree(session_dir)
        logger.info(f"Deleted session: {session_id}")
        return True
    except Exception as e:
        logger.error(f"Failed to delete session: {e}")
        return False


def clean_old_sessions(
    max_age_days: int = 30,
    agent_type: AgentType | None = None,
) -> int:
    """Clean expired sessions

    Args:
        max_age_days: Maximum retention days
        agent_type: Filter by specific Agent type

    Returns:
        Number of cleaned sessions
    """
    from datetime import timedelta

    cutoff = datetime.now() - timedelta(days=max_age_days)
    sessions = list_sessions(agent_type=agent_type, limit=1000)

    cleaned = 0
    for session in sessions:
        # 只清 frago 自己管过的会话。读取侧的放宽（只有原文副本也算一场会话）不能反过来
        # 让清理去删那些同步进来的镜像——它们目录里没有 metadata，删了就只剩 CLI 自己
        # 那一份了。
        if not is_managed_session(session.session_id, session.agent_type):
            continue
        if session.last_activity < cutoff and delete_session(
            session.session_id, session.agent_type
        ):
            cleaned += 1

    logger.info(f"Cleaned {cleaned} expired sessions")
    return cleaned
