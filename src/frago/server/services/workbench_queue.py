"""会话工作台的消息队列（per-session message queue）。

作用与边界：
1. **不在 agent 执行过程中把消息塞进其原生运行队列**（Claude Code 的 tmux 实时插话队列或
   CoreAgent 的 stdin 中途插话），因为实践证明中途插话会打断 agent 正在执行的流程。
2. 当会话正在执行（或队列中已有待发消息、或用户把消息加入队列）时，消息堆积到 frago 会话自有的
   持久化队列（``~/.frago/sessions/<family>/<sid>/workbench-queue.json``）中。
3. **自动注入条件**：当且仅当会话已停止（``stop``）且检测到含实际内容（如 assistant response 文本）的 stop 轮次出现后，
   其最后一轮实际内容会话没有未作答的交互卡，才自动从队列头部取出最早的那一条消息注入会话，并从队列中删除该消息。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from frago.server.services.timer_wheel import TimerHandle, get_default_timer_scheduler

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from frago.decision_inbox.card_parser import _extract_ui_component_dict, card_in
from frago.file_guard import locked_file
from frago.ontology.runtime import CIRCUIT_BREAKER_BLOCK_REASONS, QUEUE_RETRY_LEDGER_FIELDS
from frago.session.unified_record import UnifiedRecord

msvcrt: Any = None
if os.name == "nt":  # pragma: no cover - Windows fallback
    with contextlib.suppress(ImportError):
        import msvcrt as _msvcrt

        msvcrt = _msvcrt

logger = logging.getLogger(__name__)

QUEUE_FILENAME = "workbench-queue.json"
QUEUE_LOCK_FILENAME = "workbench-queue.lock"
INJECT_LOCK_FILENAME = "workbench-inject.lock"
QUEUE_STATE_FILENAME = "workbench-queue-state.json"

#: 活跃队列索引文件名（落在会话根下：``<会话根>/active-workbench-queues.json``）。
#:
#: **这是一份可随时重建的缓存，不是事实来源。** 它记的是「哪些会话此刻队列非空」，
#: 用来把巡检从「每次扫上万个历史目录」换成「读几百字节」。事实是每个会话目录下那份
#: ``workbench-queue.json``；索引丢了、坏了、或版本对不上，``_seed_queued_sessions_once``
#: 会全盘扫一次重建（``seeded`` 标记就是「这份索引已经由全盘扫描建过一次」）。
#: 删掉它不会丢任何用户数据，最坏后果只是下一次巡检慢一拍。
ACTIVE_QUEUES_FILENAME = "active-workbench-queues.json"
ACTIVE_QUEUES_LOCK_FILENAME = "active-workbench-queues.lock"
QUEUE_VERSION = 1

#: 跨进程注入状态锁的最大保活毫秒数（防止极端情况下进程被 SIGKILL 后残留死锁）。
CROSS_PROCESS_INJECT_STALE_MS = 60_000
#: 单会话队列锁与全局活跃队列索引锁的等待超时秒数（复用 file_guard.locked_file 退避，杜绝永久阻塞）。
_QUEUE_LOCK_TIMEOUT_S = 10.0
_ACTIVE_QUEUES_LOCK_TIMEOUT_S = 10.0

MAX_QUEUE_ITEMS = 100
MAX_TEXT = 100_000
MAX_ID = 64

#: 仅检测最后一轮实际内容会话是否存在交互卡。
TAIL_TURN_WINDOW = 1

#: 放送给前端的 WebSocket 消息类型。
WS_SESSION_QUEUE_UPDATE = "session_queue_update"

#: 队首实质投喂硬失败退避阶梯与熔断阈值（PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1）。
_HARD_FAILURE_BACKOFF_SCHEDULE_S: tuple[float, ...] = (5.0, 15.0)
_MAX_CONSECUTIVE_HARD_FAILURES: int = 3
_MAX_VIEW_DRIFT_AUTO_REBUILDS: int = 1
#: 后台巡检遭遇 ``kind=busy``（上层判闲但驱动层瞬时拒发）时的纯内存指数退避阶梯（秒）：
#: 仅抑制后台 1 秒高频空转（弹出/归还队首/刷 queue_rev 与日志），不落盘、不计入硬失败、不触发熔断。
_BUSY_BACKOFF_SCHEDULE_S: tuple[float, ...] = (2.0, 4.0, 8.0, 15.0)


def is_circuit_breaker_block_reason(reason: str | None) -> bool:
    """判断队列阻断原因是否属于故障熔断类（豁免空闲态自动解挂）。"""
    return bool(isinstance(reason, str) and reason.strip() in CIRCUIT_BREAKER_BLOCK_REASONS)


def _clear_retry_ledger_locked(st: dict[str, Any]) -> bool:
    """清空持久化队列状态中的队首硬失败退避与重建受管账本字段。"""
    changed = False
    for field in QUEUE_RETRY_LEDGER_FIELDS:
        if field in st:
            st.pop(field, None)
            changed = True
    return changed

#: 当前进程是否为长驻 ``frago server`` 主进程（持有常驻 ``coreagent_runner._sessions`` 与热池）。
_in_server_process: bool = False


def mark_server_process(active: bool = True) -> None:
    """标记当前进程是否为常驻 ``frago server`` 主进程。"""
    global _in_server_process
    _in_server_process = bool(active)


def is_server_process() -> bool:
    """返回当前进程是否为常驻 ``frago server`` 主进程。"""
    return _in_server_process

#: 引擎记账类记录：不单独构成对话轮次，也不代表用户或 agent 的实质发言。
_BOOKKEEPING_KINDS = frozenset(
    {"call.envelope", "session.state", "todo.snapshot", "usage.tick"}
)

_locks_guard = threading.Lock()
_session_locks: dict[str, threading.RLock] = {}
_file_lock_state: dict[str, list[Any]] = {}
#: 仅当平台同时无 fcntl/msvcrt 时，记录以 O_CREAT|O_EXCL 持有的注入锁文件路径以便精准解锁。
_excl_inject_lock_paths: dict[int, Path] = {}
#: 跨线程交接（如 sync=False 后台线程）注入护栏的递增唯一令牌序号（负整数，避免与线程 ident 撞号）。
_inject_guard_token_seq: int = 0
#: 当前正由本进程线程通过 ``session_inject_lock`` 持有双锁的会话：``session_id -> (thread_ident, depth)``。
_composite_inject_threads: dict[str, tuple[int, int]] = {}
#: 当前正由本进程线程通过 ``cross_process_inject_guard`` 或 ``try_auto_inject`` 持有注入锁的会话：``session_id -> owner_token``。
_active_inject_guard_threads: dict[str, int] = {}

#: 正在执行自动注入的会话集合（防止同一时刻并发触发两次 pop）。
_injecting_sessions: set[str] = set()

#: 记录每场会话上一次触发自动注入时的末尾 stop 轮次记录 ID，防止同一轮 stop 连续弹出多条消息。
_last_injected_turn: dict[str, str] = {}

#: 单调递增的轮次序号（session_id -> current turn_seq），用于拦截旧轮次迟到的完成/定时回调。
_active_turn_seq: dict[str, int] = {}

#: 单调递增的打断纪元号（session_id -> current abort_epoch），用于拦截旧纪元的自动出队回调。
_active_abort_epoch: dict[str, int] = {}

#: 当前队列非空的会话编号集合（由内存态直接维护，避免每次巡检全盘扫描）。
_queued_sessions: set[str] = set()
_seeded_from_disk: bool = False

#: 每场会话的后台静置重试定时器（session_id → TimerHandle），由共享单线程时间轮统一调度。
_settle_timers: dict[str, TimerHandle] = {}

#: 后台巡检瞬时 ``kind=busy`` 退避内存态：``session_id -> (item_id, consecutive_busy, next_retry_monotonic)``。
_busy_retry_state: dict[str, tuple[str, int, float]] = {}


def _clear_busy_retry_state(session_id: str) -> None:
    with _locks_guard:
        _busy_retry_state.pop(session_id, None)


def _record_busy_retry(session_id: str, item_id: str) -> float:
    now_mono = time.monotonic()
    with _locks_guard:
        prev = _busy_retry_state.get(session_id)
        count = (prev[1] + 1) if (prev is not None and prev[0] == item_id) else 1
        delay = _BUSY_BACKOFF_SCHEDULE_S[min(count - 1, len(_BUSY_BACKOFF_SCHEDULE_S) - 1)]
        _busy_retry_state[session_id] = (item_id, count, now_mono + delay)
        return delay


def _busy_retry_remaining_s(session_id: str, item_id: str) -> float:
    now_mono = time.monotonic()
    with _locks_guard:
        entry = _busy_retry_state.get(session_id)
        if entry is None:
            return 0.0
        rec_item_id, _count, next_mono = entry
        if rec_item_id != item_id:
            _busy_retry_state.pop(session_id, None)
            return 0.0
        remaining = next_mono - now_mono
        if remaining <= 0.0:
            return 0.0
        return remaining

#: Stop hook 或驱动层收尾通常持续 1～15 秒；首次 0.8s 探针遇到 not_stopped 时按退避序列继续重试。
SETTLE_RETRY_DELAYS: tuple[float, ...] = (
    1.0,
    1.5,
    2.0,
    2.5,
    3.0,
    4.0,
    4.0,
    5.0,
    5.0,
    5.0,
)

#: 测试或自定义注入器可替换此回调；默认使用 ``session_send.send``。
_sender_override: Callable[[str, str, str | None], Any] | None = None


class QueueError(ValueError):
    """队列请求不合规矩，路由据此返回 400。"""


class InjectLockedError(QueueError):
    """跨进程注入锁被其他执行链路占用，当前操作无法获取终端写入权。"""

    block_reason = "inject_locked"


def _thread_lock_for(session_id: str) -> threading.RLock:
    with _locks_guard:
        lock = _session_locks.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _session_locks[session_id] = lock
        return lock


@contextlib.contextmanager
def _lock_for(session_id: str, *, timeout_s: float = _QUEUE_LOCK_TIMEOUT_S) -> Iterator[None]:
    """同时获取进程内可重入线程锁与基于会话队列文件的带超时跨进程排他锁（复用 ``file_guard.locked_file``）。"""
    tlock = _thread_lock_for(session_id)
    with tlock:
        from frago.session.record_reader import UnknownSessionFamily

        target_path: Path | None = None
        try:
            d = queue_dir(session_id)
            d.mkdir(parents=True, exist_ok=True)
            target_path = d / QUEUE_FILENAME
        except (OSError, UnknownSessionFamily) as exc:
            logger.debug("队列跨进程锁定位失败，回退进程内线程锁（session=%s）：%s", session_id, exc)
        if target_path is not None:
            with locked_file(target_path, timeout_s=timeout_s, exclusive=True):
                yield
        else:
            yield


def _is_excl_lock_file_stale(lock_path: Path) -> bool:
    """检查 O_CREAT|O_EXCL 注入锁文件是否属于已退出的僵尸进程或已超时。"""
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        parts = raw.split(":", 1)
        pid = int(parts[0]) if parts and parts[0].strip().isdigit() else 0
        ts_ms = int(parts[1]) if len(parts) > 1 and parts[1].strip().isdigit() else 0
        if pid > 0 and not _pid_is_alive(pid):
            return True
        if ts_ms > 0 and (int(time.time() * 1000) - ts_ms) >= CROSS_PROCESS_INJECT_STALE_MS:
            return True
        st = lock_path.stat()
        return (time.time() - st.st_mtime) * 1000.0 >= CROSS_PROCESS_INJECT_STALE_MS
    except OSError:
        return False


def _try_acquire_inject_lock(session_id: str) -> int | None:
    """尝试以非阻塞方式获取跨进程注入排他锁（``workbench-inject.lock``）。

    若当前已有其他进程正在向该会话执行终端投喂，立即返回 ``None``；
    POSIX 优先使用 ``fcntl.flock``，Windows 使用 ``msvcrt.locking``，若两者均不可用则降级为
    原子 ``O_CREAT | O_EXCL`` 锁文件实现真实跨进程互斥；仅对尚未归属家族的全新会话返回 ``-1``。
    """
    from frago.session.record_reader import UnknownSessionFamily

    try:
        d = queue_dir(session_id)
        d.mkdir(parents=True, exist_ok=True)
    except UnknownSessionFamily:
        return -1
    except OSError as exc:
        logger.warning("创建队列注入锁目录失败（session=%s）：%s", session_id, exc)
        return None

    lock_path = d / INJECT_LOCK_FILENAME
    fd: int | None = None
    if fcntl is not None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            return None

    if msvcrt is not None:  # pragma: no cover - Windows fallback
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return fd
        except OSError:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            return None

    # 无 fcntl 且无 msvcrt：使用原子 O_CREAT | O_EXCL 锁文件提供真实跨进程互斥
    excl_flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
    for attempt in range(2):
        try:
            fd = os.open(str(lock_path), excl_flags, 0o600)
            os.write(fd, f"{os.getpid()}:{int(time.time() * 1000)}\n".encode("ascii"))
            with _locks_guard:
                _excl_inject_lock_paths[fd] = lock_path
            return fd
        except FileExistsError:
            if attempt == 0 and _is_excl_lock_file_stale(lock_path):
                with contextlib.suppress(OSError):
                    lock_path.unlink()
                continue
            return None
        except OSError:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            return None
    return None


def _release_inject_lock(fd: int | None) -> None:
    """释放 ``_try_acquire_inject_lock`` 获取的跨进程注入排他锁。"""
    if fd is None or fd < 0:
        return
    with _locks_guard:
        excl_path = _excl_inject_lock_paths.pop(fd, None)
    if excl_path is not None:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            excl_path.unlink()
        return
    if fcntl is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:  # pragma: no cover - Windows fallback
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    with contextlib.suppress(OSError):
        os.close(fd)


def _acquire_inject_guard_token(
    session_id: str,
    *,
    cross_thread: bool = False,
) -> tuple[int, int] | None:
    """原子登记 ``_active_inject_guard_threads`` 并获取跨进程注入锁，返回 ``(fd, owner_token)``。"""
    global _inject_guard_token_seq
    with _locks_guard:
        if session_id in _active_inject_guard_threads:
            return None
        if cross_thread:
            _inject_guard_token_seq += 1
            token = -_inject_guard_token_seq
        else:
            token = threading.get_ident()
        _active_inject_guard_threads[session_id] = token

    fd = _try_acquire_inject_lock(session_id)
    if fd is None:
        with _locks_guard:
            if _active_inject_guard_threads.get(session_id) == token:
                _active_inject_guard_threads.pop(session_id, None)
        return None
    return fd, token


def _release_inject_guard_token(session_id: str, fd: int | None, token: int | None) -> None:
    """释放由 ``_acquire_inject_guard_token`` 持有的跨进程锁与线程登记。"""
    try:
        _release_inject_lock(fd)
    finally:
        with _locks_guard:
            if token is not None and _active_inject_guard_threads.get(session_id) == token:
                _active_inject_guard_threads.pop(session_id, None)


@contextlib.contextmanager
def cross_process_inject_guard(session_id: str) -> Iterator[bool]:
    """供外部调用方（如 ``async_dispatch`` 兜底直发路径与两阶段派发路径）使用的非阻塞注入互斥护栏。

    同时提供进程内线程互斥（覆盖无 ``fcntl`` 平台与尚未建档的新会话）与跨进程文件排他锁。
    """
    acquired = _acquire_inject_guard_token(session_id, cross_thread=False)
    if acquired is None:
        yield False
        return
    fd, token = acquired
    try:
        yield True
    finally:
        _release_inject_guard_token(session_id, fd, token)


@contextlib.contextmanager
def session_inject_lock(
    session_id: str,
    *,
    wait_timeout_s: float = 0.5,
    retry_interval_s: float = 0.05,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Iterator[None]:
    """按固定顺序串行获取 ``workbench-queue.lock`` 与 ``workbench-inject.lock`` 的组合排他锁。

    锁序与防死锁契约：
    1. 始终先获取 ``_lock_for(session_id)``，再非阻塞尝试获取 ``cross_process_inject_guard(session_id)``；
    2. 若 ``workbench-inject.lock`` 正被其他执行链路占用，立即退出 ``_lock_for`` 后再退避等待，
       确保正在持 ``inject.lock`` 收尾并需要请求 ``_lock_for`` 的 ``try_auto_inject`` /
       ``callback_inbox_dispatcher`` 绝不会发生反向套锁死锁；
    3. 超过 ``wait_timeout_s`` 仍被占用时，抛出结构化 :class:`InjectLockedError`（``inject_locked``）。
    """
    ident = threading.get_ident()
    with _locks_guard:
        holder = _composite_inject_threads.get(session_id)
        if holder is not None and holder[0] == ident:
            _composite_inject_threads[session_id] = (ident, holder[1] + 1)
            reentrant = True
        else:
            reentrant = False

    if reentrant:
        try:
            with _lock_for(session_id):
                yield
        finally:
            with _locks_guard:
                cur = _composite_inject_threads.get(session_id)
                if cur is not None and cur[0] == ident:
                    if cur[1] <= 1:
                        _composite_inject_threads.pop(session_id, None)
                    else:
                        _composite_inject_threads[session_id] = (ident, cur[1] - 1)
        return

    deadline = clock_fn() + max(wait_timeout_s, 0.0)
    while True:
        acquired_both = False
        with _lock_for(session_id), cross_process_inject_guard(session_id) as inject_acquired:
            if inject_acquired:
                acquired_both = True
                with _locks_guard:
                    _composite_inject_threads[session_id] = (ident, 1)
                try:
                    yield
                finally:
                    with _locks_guard:
                        cur = _composite_inject_threads.get(session_id)
                        if cur is not None and cur[0] == ident:
                            if cur[1] <= 1:
                                _composite_inject_threads.pop(session_id, None)
                            else:
                                _composite_inject_threads[session_id] = (ident, cur[1] - 1)
                return
        if not acquired_both:
            remaining = deadline - clock_fn()
            if remaining <= 0:
                raise InjectLockedError("会话正在切换或投喂其他消息，请稍候再试。")
            sleep_fn(min(max(retry_interval_s, 0.0), remaining))


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_queue_state(directory: Path) -> dict[str, Any]:
    path = directory / QUEUE_STATE_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_queue_state(directory: Path, state_data: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / QUEUE_STATE_FILENAME
        tmp = target.with_name(f"{QUEUE_STATE_FILENAME}.tmp{os.getpid()}.{uuid.uuid4().hex[:6]}")
        tmp.write_text(json.dumps(state_data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)


def get_queue_delivery_receipt(session_id: str) -> dict[str, Any]:
    """读取指定会话的投递回执持久化状态（delivered_items, delivered_job_ids, inflight_item_id 等）。"""
    directory = queue_dir(session_id)
    return _read_queue_state(directory)


def sessions_root() -> Path:
    """所有会话目录的根：``<会话根>``（默认 ``~/.frago/sessions``）。

    **每次现算，不在 import 期算死。** 从前这里是拿一个虚拟会话编号
    （``"__probe__"``）去问 ``session_dir`` 要路径、再上跳两层反推出根目录：为了拿
    一个目录而先构造一场假会话，还依赖 ``session_dir`` 的层级不变。更要紧的是，
    测试里改 ``FRAGO_HOME`` / ``FRAGO_SESSION_DIR`` 时这种「算死的常量」不会跟着走——
    用例以为自己写进了临时目录，实际写到了真人会话目录里（2026-07 那次事故就是这么
    发生的）。现在改成函数式惰性求值：谁调用、按谁此刻的环境算。
    """
    from frago.session.storage import get_session_base_dir

    return get_session_base_dir()


def _sessions_root() -> Path:
    """向后兼容的私有别名；新代码用 :func:`sessions_root`。"""
    return sessions_root()


@contextlib.contextmanager
def _active_queues_file_lock(*, timeout_s: float = _ACTIVE_QUEUES_LOCK_TIMEOUT_S) -> Iterator[None]:
    root = _sessions_root()
    root.mkdir(parents=True, exist_ok=True)
    with locked_file(root / ACTIVE_QUEUES_FILENAME, timeout_s=timeout_s, exclusive=True):
        yield


def _read_active_queues_index_with_meta() -> tuple[set[str], bool]:
    root = _sessions_root()
    path = root / ACTIVE_QUEUES_FILENAME
    if not path.is_file():
        return set(), False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return set(data.get("session_ids") or []), bool(data.get("seeded", False))
        if isinstance(data, list):
            return set(data), False
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取活跃队列索引失败，按未播种空集合处理：%s（%s）", path, exc)
        return set(), False
    return set(), False


def _read_active_queues_index() -> set[str]:
    return _read_active_queues_index_with_meta()[0]


def _write_active_queues_index(sids: set[str], *, seeded: bool = False) -> None:
    root = _sessions_root()
    root.mkdir(parents=True, exist_ok=True)
    path = root / ACTIVE_QUEUES_FILENAME
    tmp = path.with_name(f"{ACTIVE_QUEUES_FILENAME}.tmp{os.getpid()}.{uuid.uuid4().hex[:6]}")
    data = {
        "version": 1,
        "session_ids": sorted(sids),
        "seeded": bool(seeded),
        "updated_at_ms": int(time.time() * 1000),
    }
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def register_active_queue_session(session_id: str) -> None:
    """原子将会话加入跨进程活跃队列索引。"""
    if not session_id:
        return
    with _locks_guard:
        _queued_sessions.add(session_id)
    try:
        with _active_queues_file_lock():
            current, is_seeded = _read_active_queues_index_with_meta()
            if session_id not in current:
                current.add(session_id)
                _write_active_queues_index(current, seeded=is_seeded)
    except Exception:
        logger.debug("Failed to register active queue session %s", session_id, exc_info=True)


def unregister_active_queue_session(session_id: str) -> None:
    """原子将已排空且无 inflight 的会话从跨进程活跃队列索引移出。"""
    if not session_id:
        return
    with _locks_guard:
        _queued_sessions.discard(session_id)
    try:
        with _active_queues_file_lock():
            current, is_seeded = _read_active_queues_index_with_meta()
            if session_id in current:
                current.discard(session_id)
                _write_active_queues_index(current, seeded=is_seeded)
    except Exception:
        logger.debug("Failed to unregister active queue session %s", session_id, exc_info=True)


def _probe_inject_lock_readonly(session_id: str) -> bool:
    """纯只读探测跨进程注入排他锁是否正被其他进程持有（绝不创建目录或 ``.lock`` 文件）。"""
    from frago.session.record_reader import UnknownSessionFamily

    try:
        lock_path = queue_dir(session_id) / INJECT_LOCK_FILENAME
    except UnknownSessionFamily:
        return False
    if not lock_path.is_file():
        return False

    if fcntl is None:
        if msvcrt is not None:  # pragma: no cover - Windows fallback
            fd_win: int | None = None
            try:
                fd_win = os.open(str(lock_path), os.O_RDWR)
                os.lseek(fd_win, 0, os.SEEK_SET)
                msvcrt.locking(fd_win, msvcrt.LK_NBLCK, 1)
                msvcrt.locking(fd_win, msvcrt.LK_UNLCK, 1)
                return False
            except OSError:
                return True
            finally:
                if fd_win is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd_win)
        return not _is_excl_lock_file_stale(lock_path)

    fd: int | None = None
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            import errno

            return exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK)
        else:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    except OSError:
        return False
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _is_cross_process_injecting(session_id: str, state_data: dict[str, Any] | None = None) -> bool:
    """检查是否有本进程或其他存活子进程正在向 ``session_id`` 投喂消息（纯只读探测，绝不建目录/锁文件）。"""
    if session_id in _injecting_sessions:
        return True
    cur_ident = threading.get_ident()
    with _locks_guard:
        composite_holder = _composite_inject_threads.get(session_id)
        guard_holder = _active_inject_guard_threads.get(session_id)
    if guard_holder is not None and guard_holder != cur_ident:
        return True
    if (
        composite_holder is None or composite_holder[0] != cur_ident
    ) and _probe_inject_lock_readonly(session_id):
        return True
    if state_data is None:
        from frago.session.record_reader import UnknownSessionFamily

        state_data = {}
        with contextlib.suppress(OSError, UnknownSessionFamily):
            state_data = _read_queue_state(queue_dir(session_id))
    inj_pid = state_data.get("injecting_pid")
    inj_started = state_data.get("injecting_started_at_ms")
    if isinstance(inj_pid, int) and inj_pid > 0:
        now_ms = int(time.time() * 1000)
        started_ms = int(inj_started) if isinstance(inj_started, (int, float)) else 0
        if (now_ms - started_ms) < CROSS_PROCESS_INJECT_STALE_MS and _pid_is_alive(inj_pid):
            return True
    return False


def _cancel_settle_timer(session_id: str) -> None:
    with _locks_guard:
        timer = _settle_timers.pop(session_id, None)
    if timer is not None:
        timer.cancel()


def reset_runtime_state() -> None:
    """清理内存态锁与注入游标（供单元测试隔离使用）。"""
    global _seeded_from_disk, _inject_guard_token_seq
    with _locks_guard:
        timers = list(_settle_timers.values())
        _settle_timers.clear()
        _session_locks.clear()
        _file_lock_state.clear()
        _excl_inject_lock_paths.clear()
        _inject_guard_token_seq = 0
        _composite_inject_threads.clear()
        _active_inject_guard_threads.clear()
        _injecting_sessions.clear()
        _last_injected_turn.clear()
        _active_turn_seq.clear()
        _active_abort_epoch.clear()
        _queued_sessions.clear()
        _busy_retry_state.clear()
        _seeded_from_disk = False
    for timer in timers:
        timer.cancel()


def queue_dir(session_id: str) -> Path:
    """该会话的持久化边车目录（与 ``workbench-marks.json`` 同目录）。"""
    from frago.server.services.session_observer import session_dir
    from frago.session.record_reader import detect_family

    family = detect_family(session_id)
    return session_dir(session_id, family)


def empty_queue() -> dict[str, Any]:
    return {"version": QUEUE_VERSION, "items": []}


def _normalize_item(raw: Any, *, from_disk: bool = False) -> dict[str, Any]:
    """把一条原始队列项规整成内部形态。

    ``from_disk=True`` 表示这条是从队列文件里读回来的（可能是 2026-11 之前写下的旧条目），
    此时才允许那条一次性的 ``job_id`` 文本反解迁移；入队路径一律 ``from_disk=False``，
    要求入队方把 ``job_id`` 当结构化字段传进来。
    """
    if not isinstance(raw, dict):
        raise QueueError("队列项必须是对象")
    item_id = str(raw.get("id") or "").strip()
    if not item_id or len(item_id) > MAX_ID:
        raise QueueError("队列项 id 无效")
    text = raw.get("text", "")
    if not isinstance(text, str) or len(text) > MAX_TEXT:
        raise QueueError("队列项 text 无效或超长")
    prompt = raw.get("prompt", text)
    if not isinstance(prompt, str) or not prompt.strip():
        raise QueueError("队列项 prompt 不能为空")
    skills_raw = raw.get("skills") or []
    if not isinstance(skills_raw, list) or not all(isinstance(s, str) for s in skills_raw):
        raise QueueError("队列项 skills 必须是字符串列表")
    image_paths_raw = raw.get("image_paths") or []
    doc_paths_raw = raw.get("doc_paths") or []
    image_paths = [str(p) for p in image_paths_raw if isinstance(p, str)]
    doc_paths = [str(p) for p in doc_paths_raw if isinstance(p, str)]
    attachments = raw.get("attachments")
    if isinstance(attachments, bool) or not isinstance(attachments, int):
        attachments = len(image_paths) + len(doc_paths)
    created_at = raw.get("created_at", 0)
    if isinstance(created_at, bool) or not isinstance(created_at, int):
        created_at = int(time.time() * 1000)
    cwd = raw.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        cwd = None
    job_id = raw.get("job_id")
    if job_id is not None and not isinstance(job_id, str):
        job_id = str(job_id)
    if not job_id and from_disk and isinstance(prompt, str):
        # ── 一次性兼容迁移（只对读旧文件生效） ──────────────────────────────
        # 2026-11 之前写下的队列文件里，回传条目的 `job_id` 只存在于提示词文本的
        # `<frago-async-callback job_id="...">` 标签里，没有独立字段。读旧文件时不反解，
        # 等于把这些历史条目从「可幂等去重」降级成「可能重复投喂」，所以留这最后一条
        # 迁移路径。
        #
        # **退役说明**：新写入的条目一律由入队方传结构化 `job_id`（`enqueue(job_id=...)`），
        # 入队路径不会走到这里。等旧队列文件自然排空（或统一清理一次）后，本分支连同
        # 模块顶部的 `re` 导入一并删除。此前这条反解在 `_normalize_item` / `enqueue` /
        # `try_auto_inject` 三处各写一遍，三处都会随标签格式变化静默失配。
        m = re.search(r'<frago-async-callback[^>]*job_id="([^"]+)"', prompt)
        if m:
            job_id = m.group(1)
    return {
        "id": item_id,
        "text": text,
        "skills": list(skills_raw),
        "image_paths": image_paths,
        "doc_paths": doc_paths,
        "attachments": max(0, attachments),
        "prompt": prompt,
        "cwd": cwd,
        "job_id": job_id,
        "created_at": created_at,
    }


def _public_item(item: dict[str, Any]) -> dict[str, Any]:
    """返回给前端展示的字段。"""
    res: dict[str, Any] = {
        "id": item["id"],
        "text": item["text"],
        "skills": item.get("skills") or [],
        "attachments": item.get("attachments", 0),
        "created_at": item.get("created_at", 0),
    }
    if item.get("job_id"):
        res["job_id"] = item["job_id"]
    return res


def read_queue(directory: Path) -> dict[str, Any]:
    path = directory / QUEUE_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty_queue()
    except (OSError, ValueError) as exc:
        logger.warning("消息队列文件读取失败，按空队列处理：%s（%s）", path, exc)
        return empty_queue()
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return empty_queue()
    items: list[dict[str, Any]] = []
    for raw in data["items"]:
        try:
            # 从盘上读回来的条目可能来自 2026-11 之前，允许那条一次性 job_id 迁移。
            items.append(_normalize_item(raw, from_disk=True))
        except QueueError as exc:
            logger.warning("跳过损坏的队列项：%s（%s）", path, exc)
    return {"version": QUEUE_VERSION, "items": items}


def write_queue(directory: Path, queue_data: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / QUEUE_FILENAME
    tmp = target.with_name(f"{QUEUE_FILENAME}.tmp{os.getpid()}.{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def current_abort_epoch(session_id: str) -> int:
    """读取会话当前生效的 ``abort_epoch``（综合内存与落盘状态取较大值）。"""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return 0
    with _locks_guard:
        mem_epoch = _active_abort_epoch.get(clean_sid, 0)
    try:
        disk_epoch = int(_read_queue_state(queue_dir(clean_sid)).get("abort_epoch") or 0)
    except (TypeError, ValueError):
        disk_epoch = 0
    return max(mem_epoch, disk_epoch)


def sync_abort_epoch(session_id: str, epoch: int) -> int:
    """幂等推进会话 ``abort_epoch``，若推进则立即作废过期静置定时器。"""
    clean_sid = str(session_id or "").strip()
    target = max(0, int(epoch))
    if not clean_sid or target <= 0:
        return current_abort_epoch(clean_sid)
    timer = None
    with _locks_guard:
        cur = _active_abort_epoch.get(clean_sid, 0)
        if target > cur:
            _active_abort_epoch[clean_sid] = target
            cur = target
            timer = _settle_timers.pop(clean_sid, None)
    if timer is not None:
        timer.cancel()
    return cur


def _bump_queue_rev_locked(directory: Path, st: dict[str, Any] | None = None) -> int:
    """在已持有 ``_lock_for(session_id)`` 时原子递增并返回持久化的单调 ``queue_rev``。"""
    state = dict(st) if st is not None else _read_queue_state(directory)
    try:
        cur = max(0, int(state.get("queue_rev") or 0))
    except (TypeError, ValueError):
        cur = 0
    next_rev = cur + 1
    state["queue_rev"] = next_rev
    _write_queue_state(directory, state)
    if st is not None:
        st["queue_rev"] = next_rev
    return next_rev


def current_queue_rev(session_id: str) -> int:
    """只读返回会话队列当前单调版本号 ``queue_rev``（未初始化时为 0）。"""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return 0
    persisted = _read_queue_state(queue_dir(clean_sid))
    try:
        return max(0, int(persisted.get("queue_rev") or 0))
    except (TypeError, ValueError):
        return 0


def _ctrl_from_persisted_locked(
    session_id: str,
    persisted: Mapping[str, Any],
) -> dict[str, Any]:
    """在已持锁临界区内，直接从同一份 ``persisted`` 字典构造控制态（零二次读盘）。"""
    clean_sid = str(session_id or "").strip()
    try:
        disk_epoch = int(persisted.get("abort_epoch") or 0)
    except (TypeError, ValueError):
        disk_epoch = 0
    try:
        queue_rev = max(0, int(persisted.get("queue_rev") or 0))
    except (TypeError, ValueError):
        queue_rev = 0
    with _locks_guard:
        mem_epoch = _active_abort_epoch.get(clean_sid, 0)
        epoch = max(mem_epoch, disk_epoch)
        if clean_sid and epoch > mem_epoch:
            _active_abort_epoch[clean_sid] = epoch
    queue_suspended = bool(persisted.get("queue_suspended"))
    block_reason = persisted.get("block_reason")
    if queue_suspended and not block_reason:
        block_reason = "queue_suspended"
    return {
        "queue_suspended": queue_suspended,
        "abort_epoch": epoch,
        "queue_rev": queue_rev,
        "block_reason": block_reason if isinstance(block_reason, str) else None,
    }


def _card_and_stop_fields_for_items(
    session_id: str,
    raw_items: Sequence[Mapping[str, Any]],
    *,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """基于同一锁内队列快照与末轮记录计算卡片阻塞双字段与 ``stop_turn_id``。"""
    recs = records
    if recs is None:
        from frago.session import record_reader
        from frago.session.record_reader import UnknownSessionFamily

        try:
            recs = record_reader.read_records(session_id, tail=True, limit=200)
        except UnknownSessionFamily:
            recs = []
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "读取会话末轮记录计算队列门控快照失败（session=%s）：%s",
                session_id,
                exc,
            )
            recs = []

    stop_turn_id = detect_stop_turn_id(recs) if recs else None
    blocked_by_card = (
        has_interactive_card_in_tail_turns(recs, window=TAIL_TURN_WINDOW) if recs else False
    )
    head_is_card_answer = False
    if blocked_by_card and raw_items:
        head_text = str(raw_items[0].get("text") or "")
        head_is_card_answer = head_text.lstrip().startswith("【answer】")
    effective_blocked_by_card = bool(blocked_by_card and not head_is_card_answer)
    return {
        "stop_turn_id": stop_turn_id,
        "blocked_by_card": blocked_by_card,
        "head_is_card_answer": head_is_card_answer,
        "effective_blocked_by_card": effective_blocked_by_card,
        "_records": recs,
    }


def _build_ctrl_snapshot_locked(
    session_id: str,
    persisted: Mapping[str, Any],
    raw_items: Sequence[Mapping[str, Any]],
    *,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """在 ``_lock_for(session_id)`` 释放前一次性组装原子控制态快照（含水标与卡片门控双字段）。"""
    ctrl = _ctrl_from_persisted_locked(session_id, persisted)
    card_fields = _card_and_stop_fields_for_items(session_id, raw_items, records=records)
    return {
        **ctrl,
        "stop_turn_id": card_fields["stop_turn_id"],
        "blocked_by_card": card_fields["blocked_by_card"],
        "effective_blocked_by_card": card_fields["effective_blocked_by_card"],
        "head_is_card_answer": card_fields["head_is_card_answer"],
    }


def get_queue_control_state(session_id: str) -> dict[str, Any]:
    """读取会话队列的挂起状态、阻断原因、``abort_epoch`` 与单调 ``queue_rev``。"""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return {"queue_suspended": False, "abort_epoch": 0, "queue_rev": 0, "block_reason": None}
    persisted = _read_queue_state(queue_dir(clean_sid))
    return _ctrl_from_persisted_locked(clean_sid, persisted)


def _suspend_queue_impl(
    session_id: str,
    *,
    abort_epoch: int | None = None,
    block_reason: str = "queue_suspended",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    clean_sid = str(session_id or "").strip()
    with _lock_for(clean_sid):
        directory = queue_dir(clean_sid)
        st = _read_queue_state(directory)
        try:
            cur_disk = int(st.get("abort_epoch") or 0)
        except (TypeError, ValueError):
            cur_disk = 0
        with _locks_guard:
            cur_mem = _active_abort_epoch.get(clean_sid, 0)
            base_epoch = max(cur_disk, cur_mem)
            next_epoch = (
                int(abort_epoch)
                if abort_epoch is not None and int(abort_epoch) > base_epoch
                else base_epoch + 1
            )
            _active_abort_epoch[clean_sid] = next_epoch
            _busy_retry_state.pop(clean_sid, None)
            timer = _settle_timers.pop(clean_sid, None)
        if timer is not None:
            timer.cancel()
        st["queue_suspended"] = True
        st["abort_epoch"] = next_epoch
        st["block_reason"] = block_reason or "queue_suspended"
        st["suspended_at_ms"] = int(time.time() * 1000)
        _bump_queue_rev_locked(directory, st)
        items = list(read_queue(directory)["items"])
        ctrl_snapshot = _build_ctrl_snapshot_locked(clean_sid, st, items)
        public_items = [_public_item(it) for it in items]
    _emit_queue_update(clean_sid, items, ctrl=ctrl_snapshot)
    return public_items, ctrl_snapshot


def suspend_queue_atomic(
    session_id: str,
    *,
    abort_epoch: int | None = None,
    block_reason: str = "queue_suspended",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """挂起自动出队注入并原子返回临界区内一致的 ``(public_items, ctrl_snapshot)``。"""
    return _suspend_queue_impl(session_id, abort_epoch=abort_epoch, block_reason=block_reason)


def suspend_queue(
    session_id: str,
    *,
    abort_epoch: int | None = None,
    block_reason: str = "queue_suspended",
) -> dict[str, Any]:
    """挂起该会话的自动出队注入（只留队、不抢注），并原子推进 ``abort_epoch``。"""
    _public_items, ctrl_snapshot = _suspend_queue_impl(
        session_id, abort_epoch=abort_epoch, block_reason=block_reason
    )
    return {
        "queue_suspended": True,
        "abort_epoch": int(ctrl_snapshot["abort_epoch"]),
        "queue_rev": int(ctrl_snapshot["queue_rev"]),
        "block_reason": ctrl_snapshot["block_reason"],
    }


def _resume_queue_impl(
    session_id: str,
    *,
    abort_epoch: int | None = None,
    block_reason: str | None = None,
    schedule_if_nonempty: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    clean_sid = str(session_id or "").strip()
    with _lock_for(clean_sid):
        directory = queue_dir(clean_sid)
        st = _read_queue_state(directory)
        try:
            cur_disk = int(st.get("abort_epoch") or 0)
        except (TypeError, ValueError):
            cur_disk = 0
        with _locks_guard:
            cur_mem = _active_abort_epoch.get(clean_sid, 0)
            epoch = max(cur_disk, cur_mem)
            if abort_epoch is not None and int(abort_epoch) > epoch:
                epoch = int(abort_epoch)
            _active_abort_epoch[clean_sid] = epoch
        st["queue_suspended"] = False
        st["abort_epoch"] = epoch
        st.pop("suspended_at_ms", None)
        _clear_retry_ledger_locked(st)
        if block_reason:
            st["block_reason"] = block_reason
        else:
            st.pop("block_reason", None)
        _bump_queue_rev_locked(directory, st)
        items = list(read_queue(directory)["items"])
        ctrl_snapshot = _build_ctrl_snapshot_locked(clean_sid, st, items)
        public_items = [_public_item(it) for it in items]
    _emit_queue_update(clean_sid, items, ctrl=ctrl_snapshot)
    if schedule_if_nonempty and items:
        schedule_auto_inject_after_settle(clean_sid, delay_s=0.3)
    return public_items, ctrl_snapshot


def resume_queue_atomic(
    session_id: str,
    *,
    abort_epoch: int | None = None,
    block_reason: str | None = None,
    schedule_if_nonempty: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """解除队列挂起态并原子返回临界区内一致的 ``(public_items, ctrl_snapshot)``。"""
    return _resume_queue_impl(
        session_id,
        abort_epoch=abort_epoch,
        block_reason=block_reason,
        schedule_if_nonempty=schedule_if_nonempty,
    )


def resume_queue(
    session_id: str,
    *,
    abort_epoch: int | None = None,
    block_reason: str | None = None,
) -> dict[str, Any]:
    """解除队列挂起态，恢复在当前 ``abort_epoch`` 下的后续自动续发能力。"""
    _public_items, ctrl_snapshot = _resume_queue_impl(
        session_id, abort_epoch=abort_epoch, block_reason=block_reason
    )
    return {
        "queue_suspended": False,
        "abort_epoch": int(ctrl_snapshot["abort_epoch"]),
        "queue_rev": int(ctrl_snapshot["queue_rev"]),
        "block_reason": ctrl_snapshot["block_reason"],
    }


def _emit_queue_update(
    session_id: str,
    items: list[dict[str, Any]],
    *,
    ctrl: dict[str, Any] | None = None,
) -> None:
    """Invoke `_broadcast_queue_update` with atomic `ctrl`, gracefully supporting 2-arg test stubs."""
    try:
        _broadcast_queue_update(session_id, items, ctrl=ctrl)
    except TypeError as exc:
        if "ctrl" in str(exc):
            _broadcast_queue_update(session_id, items)
        else:
            raise


def _broadcast_queue_update(
    session_id: str,
    items: list[dict[str, Any]],
    *,
    ctrl: Mapping[str, Any] | None = None,
) -> None:
    """通过 WebSocket 广播队列变更，让会话工作台实时刷新队列条。

    必须优先接收写操作临界区内产出的原子 ``ctrl`` 快照，严禁解锁后再二次读盘导致旧列表错贴新版本号。
    """
    try:
        from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
        from frago.server.websocket import create_message, get_server_boot_id, manager

        bridge = WorkbenchStreamBridge.get_instance()
        loop = bridge._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        if ctrl is None:
            with _lock_for(session_id):
                directory = queue_dir(session_id)
                st = _read_queue_state(directory)
                ctrl = _build_ctrl_snapshot_locked(session_id, st, items)
        msg = create_message(
            WS_SESSION_QUEUE_UPDATE,
            {
                "session_id": session_id,
                "items": [_public_item(it) for it in items],
                "queue_rev": int(ctrl.get("queue_rev") or 0),
                "abort_epoch": int(ctrl.get("abort_epoch") or 0),
                "queue_suspended": bool(ctrl.get("queue_suspended", False)),
                "block_reason": ctrl.get("block_reason"),
                "blocked_by_card": bool(ctrl.get("blocked_by_card", False)),
                "effective_blocked_by_card": bool(ctrl.get("effective_blocked_by_card", False)),
                "head_is_card_answer": bool(ctrl.get("head_is_card_answer", False)),
                "stop_turn_id": ctrl.get("stop_turn_id"),
                "server_boot_id": get_server_boot_id(),
            },
        )
        asyncio.run_coroutine_threadsafe(manager.broadcast(msg), loop)
    except Exception:  # noqa: BLE001 — 广播失败不影响落盘数据
        logger.debug("广播消息队列更新失败（session=%s）", session_id, exc_info=True)


def list_queue_readonly(session_id: str) -> list[dict[str, Any]]:
    """纯只读读取会话当前的排队消息列表（绝不创建目录或 ``.lock`` 文件，供对账接口使用）。"""
    d = queue_dir(session_id)
    if not (d / QUEUE_FILENAME).is_file():
        return []
    with _thread_lock_for(session_id):
        data = read_queue(d)
        return [_public_item(it) for it in data["items"]]


def list_raw_queue_readonly(session_id: str) -> list[dict[str, Any]]:
    """纯只读读取包含完整 ``prompt`` 的内部队列列表（绝不创建目录或 ``.lock`` 文件）。"""
    d = queue_dir(session_id)
    if not (d / QUEUE_FILENAME).is_file():
        return []
    with _thread_lock_for(session_id):
        data = read_queue(d)
        return list(data["items"])


def list_queue(session_id: str) -> list[dict[str, Any]]:
    """读取会话当前的排队消息列表（供接口返回）。"""
    with _lock_for(session_id):
        data = read_queue(queue_dir(session_id))
        return [_public_item(it) for it in data["items"]]


def list_raw_queue(session_id: str) -> list[dict[str, Any]]:
    """读取包含完整 ``prompt`` 的内部队列列表。"""
    with _lock_for(session_id):
        data = read_queue(queue_dir(session_id))
        return list(data["items"])


def _enqueue_impl(
    session_id: str,
    *,
    text: str,
    prompt: str,
    skills: list[str] | None = None,
    image_paths: list[str] | None = None,
    doc_paths: list[str] | None = None,
    cwd: str | None = None,
    job_id: str | None = None,
    auto_schedule: bool = True,
    prepend: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    if not prompt.strip():
        raise QueueError("要入队的消息内容不能为空")
    if (
        "<frago-async-callback" in prompt
        or "<frago-async-callbacks" in prompt
        or "<frago-async-callback" in text
        or "<frago-async-callbacks" in text
    ):
        raise QueueError("异步回执不得写入 Next Task 人类队列，请走 CallbackInbox")
    imgs = list(image_paths or [])
    docs = list(doc_paths or [])
    now_ms = int(time.time() * 1000)
    item = _normalize_item(
        {
            "id": f"q-{now_ms}-{uuid.uuid4().hex[:6]}",
            "text": text.strip(),
            "skills": list(skills or []),
            "image_paths": imgs,
            "doc_paths": docs,
            "attachments": len(imgs) + len(docs),
            "prompt": prompt,
            "cwd": cwd,
            "job_id": job_id,
            "created_at": now_ms,
        }
    )
    with _lock_for(session_id):
        directory = queue_dir(session_id)
        data = read_queue(directory)
        if len(data["items"]) >= MAX_QUEUE_ITEMS:
            raise QueueError(f"消息队列已满（最多 {MAX_QUEUE_ITEMS} 条）")
        if prepend:
            data["items"].insert(0, item)
        else:
            data["items"].append(item)
        write_queue(directory, data)
        st = _read_queue_state(directory)
        _bump_queue_rev_locked(directory, st)
        items = list(data["items"])
        ctrl_snapshot = _build_ctrl_snapshot_locked(session_id, st, items)
        public_items = [_public_item(it) for it in items]
    register_active_queue_session(session_id)
    _emit_queue_update(session_id, items, ctrl=ctrl_snapshot)
    if auto_schedule and _sender_override is None and not ctrl_snapshot["queue_suspended"]:
        is_card_answer = prepend and text.lstrip().startswith("【answer】")
        schedule_auto_inject_after_settle(
            session_id,
            delay_s=0.05 if is_card_answer else 0.3,
        )
    return _public_item(item), public_items, ctrl_snapshot


def enqueue_atomic(
    session_id: str,
    *,
    text: str,
    prompt: str,
    skills: list[str] | None = None,
    image_paths: list[str] | None = None,
    doc_paths: list[str] | None = None,
    cwd: str | None = None,
    job_id: str | None = None,
    auto_schedule: bool = True,
    prepend: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """入队并原子返回临界区内产出的 ``(public_item, public_items, ctrl_snapshot)``。"""
    return _enqueue_impl(
        session_id,
        text=text,
        prompt=prompt,
        skills=skills,
        image_paths=image_paths,
        doc_paths=doc_paths,
        cwd=cwd,
        job_id=job_id,
        auto_schedule=auto_schedule,
        prepend=prepend,
    )


def enqueue(
    session_id: str,
    *,
    text: str,
    prompt: str,
    skills: list[str] | None = None,
    image_paths: list[str] | None = None,
    doc_paths: list[str] | None = None,
    cwd: str | None = None,
    job_id: str | None = None,
    auto_schedule: bool = True,
    prepend: bool = False,
) -> dict[str, Any]:
    """把一条消息追加到会话自有队列末尾（FIFO）。

    ``job_id`` 是**结构化身份**，要幂等去重就由入队方传进来；这里不再从 ``prompt`` 文本
    里反解（那条路只在 ``read_queue`` 读旧文件时作为一次性迁移保留）。传不传都能入队，
    区别只在于：带了 ``job_id`` 的条目在投喂前能判「这场会话历史里是否已经收到过同一份
    回传」，不带就没有这道保护。
    """
    public_item, _public_items, _ctrl = _enqueue_impl(
        session_id,
        text=text,
        prompt=prompt,
        skills=skills,
        image_paths=image_paths,
        doc_paths=doc_paths,
        cwd=cwd,
        job_id=job_id,
        auto_schedule=auto_schedule,
        prepend=prepend,
    )
    return public_item


def _remove_item_impl(
    session_id: str, item_id: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    resumed_from_circuit = False
    should_unregister = False
    with _lock_for(session_id):
        directory = queue_dir(session_id)
        data = read_queue(directory)
        before = len(data["items"])
        old_head_id = data["items"][0]["id"] if data["items"] else None
        removed_ids = [it["id"] for it in data["items"] if it["id"] == item_id]
        data["items"] = [it for it in data["items"] if it["id"] != item_id]
        st = _read_queue_state(directory)
        if len(data["items"]) != before:
            write_queue(directory, data)
            rem_list = list(st.get("removed_item_ids") or [])
            rem_list.extend(removed_ids)
            st["removed_item_ids"] = rem_list[-50:]
            new_head_id = data["items"][0]["id"] if data["items"] else None
            retry_item_id = st.get("retry_item_id")
            fault_head_cleared = bool(
                (not data["items"])
                or (retry_item_id and new_head_id != retry_item_id)
                or (
                    old_head_id == item_id
                    and is_circuit_breaker_block_reason(st.get("block_reason"))
                )
            )
            if fault_head_cleared:
                _clear_retry_ledger_locked(st)
                if st.get("queue_suspended") and is_circuit_breaker_block_reason(
                    st.get("block_reason")
                ):
                    st["queue_suspended"] = False
                    st.pop("block_reason", None)
                    st.pop("suspended_at_ms", None)
                    resumed_from_circuit = True
            _bump_queue_rev_locked(directory, st)
        items = list(data["items"])
        should_unregister = (not items) and (not st.get("inflight_item_id"))
        ctrl_snapshot = _build_ctrl_snapshot_locked(session_id, st, items)
        public_items = [_public_item(it) for it in items]
    _clear_busy_retry_state(session_id)
    if not items:
        if should_unregister:
            unregister_active_queue_session(session_id)
        _cancel_settle_timer(session_id)
    _emit_queue_update(session_id, items, ctrl=ctrl_snapshot)
    if resumed_from_circuit and items:
        schedule_auto_inject_after_settle(session_id, delay_s=0.3)
    return public_items, ctrl_snapshot


def remove_item_atomic(session_id: str, item_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """删除指定队列项并原子返回临界区内一致的 ``(public_items, ctrl_snapshot)``。"""
    return _remove_item_impl(session_id, item_id)


def remove_item(session_id: str, item_id: str) -> list[dict[str, Any]]:
    """从队列中删除指定 ``item_id`` 的消息，返回删除后的公开列表。"""
    public_items, _ctrl = _remove_item_impl(session_id, item_id)
    return public_items


def _reorder_queue_impl(
    session_id: str, item_ids: list[str]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    resumed_from_circuit = False
    should_unregister = False
    with _lock_for(session_id):
        directory = queue_dir(session_id)
        data = read_queue(directory)
        old_head_id = data["items"][0]["id"] if data["items"] else None
        by_id = {it["id"]: it for it in data["items"]}
        seen: set[str] = set()
        next_items: list[dict[str, Any]] = []
        for iid in item_ids:
            if iid in by_id and iid not in seen:
                next_items.append(by_id[iid])
                seen.add(iid)
        dropped_ids = [it["id"] for it in data["items"] if it["id"] not in seen]
        data["items"] = next_items
        write_queue(directory, data)
        st = _read_queue_state(directory)
        if dropped_ids:
            rem_list = list(st.get("removed_item_ids") or [])
            rem_list.extend(dropped_ids)
            st["removed_item_ids"] = rem_list[-50:]
        new_head_id = next_items[0]["id"] if next_items else None
        retry_item_id = st.get("retry_item_id")
        fault_head_cleared = bool(
            (not next_items)
            or (retry_item_id and new_head_id != retry_item_id)
            or (
                old_head_id
                and new_head_id != old_head_id
                and is_circuit_breaker_block_reason(st.get("block_reason"))
            )
        )
        if fault_head_cleared:
            _clear_retry_ledger_locked(st)
            if st.get("queue_suspended") and is_circuit_breaker_block_reason(
                st.get("block_reason")
            ):
                st["queue_suspended"] = False
                st.pop("block_reason", None)
                st.pop("suspended_at_ms", None)
                resumed_from_circuit = True
        _bump_queue_rev_locked(directory, st)
        items = list(data["items"])
        should_unregister = (not items) and (not st.get("inflight_item_id"))
        ctrl_snapshot = _build_ctrl_snapshot_locked(session_id, st, items)
        public_items = [_public_item(it) for it in items]
    _clear_busy_retry_state(session_id)
    if not items:
        if should_unregister:
            unregister_active_queue_session(session_id)
        _cancel_settle_timer(session_id)
    _emit_queue_update(session_id, items, ctrl=ctrl_snapshot)
    if resumed_from_circuit and items:
        schedule_auto_inject_after_settle(session_id, delay_s=0.3)
    return public_items, ctrl_snapshot


def reorder_queue_atomic(
    session_id: str, item_ids: list[str]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """重排队列并原子返回临界区内一致的 ``(public_items, ctrl_snapshot)``。"""
    return _reorder_queue_impl(session_id, item_ids)


def reorder_queue(session_id: str, item_ids: list[str]) -> list[dict[str, Any]]:
    """按给定的 ``item_ids`` 顺序重排或裁剪队列，返回更新后的公开列表。"""
    public_items, _ctrl = _reorder_queue_impl(session_id, item_ids)
    return public_items


def _pop_earliest_impl(
    session_id: str,
    *,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
    should_unregister = False
    with _lock_for(session_id):
        directory = queue_dir(session_id)
        data = read_queue(directory)
        st = _read_queue_state(directory)
        if not data["items"]:
            should_unregister = not st.get("inflight_item_id")
            ctrl_snapshot = _build_ctrl_snapshot_locked(session_id, st, [], records=records)
            earliest = None
            items: list[dict[str, Any]] = []
        else:
            earliest = data["items"].pop(0)
            write_queue(directory, data)
            _bump_queue_rev_locked(directory, st)
            items = list(data["items"])
            should_unregister = (not items) and (not st.get("inflight_item_id"))
            ctrl_snapshot = _build_ctrl_snapshot_locked(session_id, st, items, records=records)
    if should_unregister:
        unregister_active_queue_session(session_id)
    if earliest is not None:
        _emit_queue_update(session_id, items, ctrl=ctrl_snapshot)
    return earliest, [_public_item(it) for it in items], ctrl_snapshot


def pop_earliest(session_id: str) -> dict[str, Any] | None:
    """弹出队列里最早的那一条消息（队首），并从持久化队列里删除。"""
    earliest, _items, _ctrl = _pop_earliest_impl(session_id)
    return earliest


def prepend_item(session_id: str, item: dict[str, Any]) -> None:
    """当自动注入因瞬时忙碌未能投出时，把刚取出的消息放回队首，避免丢消息。"""
    with _lock_for(session_id):
        directory = queue_dir(session_id)
        data = read_queue(directory)
        st = _read_queue_state(directory)
        if not any(it["id"] == item["id"] for it in data["items"]):
            data["items"].insert(0, _normalize_item(item))
            write_queue(directory, data)
            _bump_queue_rev_locked(directory, st)
        items = list(data["items"])
        ctrl_snapshot = _build_ctrl_snapshot_locked(session_id, st, items)
    register_active_queue_session(session_id)
    _emit_queue_update(session_id, items, ctrl=ctrl_snapshot)


# ── 轮次切分与最后一轮交互卡检测 ────────────────────────────────────


def _record_field(rec: UnifiedRecord | dict[str, Any], name: str, default: Any = None) -> Any:
    if isinstance(rec, dict):
        return rec.get(name, default)
    return getattr(rec, name, default)


def _has_substantive_assistant_response(rec: UnifiedRecord | dict[str, Any]) -> bool:
    """判断单条主会话记录是否为含实际文本内容的 assistant 回复（``agent.say`` 非空文本）。"""
    agent_path = _record_field(rec, "agent_path") or []
    if agent_path:
        return False
    if _record_field(rec, "kind") != "agent.say":
        return False
    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return False
    text = payload.get("text")
    return isinstance(text, str) and bool(text.strip())


#: 相邻记录之间超过这个间隔，说明 agent 已经停过一段（人在等，或定时器在等），不再算同一轮。
#:
#: 取 120 秒：正常工具流的间隔是秒级，切不到；而「每隔 45～120 秒自查一次」的长驻轮询会被
#: 切成独立轮次。2026-11-13 那场会话正是因为没有这道切分，把 11:38～15:42 四个多小时、
#: 中间无人发言的全部内容算成一个巨型末轮，轮内任何一次误判都无法被后续轮次冲掉。
TURN_SILENCE_GAP_MS = 120_000

#: 定时唤醒类工具：agent 给自己挂定时器，或查看 / 撤销定时器，标志新一轮自查开始。
_ASYNC_WAKEUP_TOOL_NAMES = frozenset(
    {"schedulewakeup", "croncreate", "crondelete", "cronlist"}
)


def _record_ts_ms(rec: UnifiedRecord | dict[str, Any]) -> int | None:
    """取记录的毫秒时间戳；缺失或形状不对时返回 ``None``（此时不做静默切分）。"""
    ts = _record_field(rec, "ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    return int(ts)


def _is_async_wakeup_boundary(rec: UnifiedRecord | dict[str, Any]) -> bool:
    """这条记录是否标志「一次异步定时唤醒」的开始。

    两种形态：agent 自己挂 / 查定时器（``schedule`` 族工具调用），以及后台任务跑完那一刻
    落下的通知（``task-notification`` 注入）。两者都意味着上一段自查到此为止、下一段另起。
    """
    kind = _record_field(rec, "kind")
    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return False
    if kind == "tool.call":
        family = str(payload.get("tool_family") or "").strip().lower()
        name = str(payload.get("tool_name") or "").strip().lower()
        return family == "schedule" or name in _ASYNC_WAKEUP_TOOL_NAMES
    if kind == "context.inject":
        return (
            payload.get("channel") == "task-notification"
            or payload.get("source") == "task-notification"
        )
    return False


def _has_ui_decision_card(text: str) -> bool:
    """检查文本是否包含 ``frago_ui_component == "decision-card"`` 结构。"""
    if not text or '"frago_ui_component"' not in text:
        return False
    if _extract_ui_component_dict(text) is not None:
        return True
    idx = text.rfind('"frago_ui_component"')
    start = text.rfind("{", 0, idx)
    if start < 0:
        return False
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError:
        return False
    return isinstance(obj, dict) and obj.get("frago_ui_component") == "decision-card"


#: 独立的 ``frago ask`` / ``frago app ask`` 命令行：命令名之前只允许 shell 连接符与空白，
#: 命令名之后只允许选项与空白。用来把「真的挂了张卡」和「命令回显里出现卡片 JSON」分开。
_ASK_HELP_FLAG_RE = re.compile(r"(?:^|\s)(?:-h|--help|--version)\b")
_ENV_ASSIGN_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_FRAGO_EXEC_TOKEN_RE = re.compile(r"^(?:[A-Za-z0-9_./-]*/)?frago(?:\.exe)?$")
_SETUP_ONLY_CMDS = frozenset({"cd", "pushd", "popd", "export", "unset", "set", "true", ":"})
#: 回显/校验/测试脚手架命令：与 ``frago ask`` 混排在一条复合命令里时，视为命令行测试回显而非真实挂卡。
_NON_ASK_ECHO_OR_TEST_CMDS = frozenset(
    {
        "echo",
        "printf",
        "cat",
        "head",
        "tail",
        "sed",
        "awk",
        "grep",
        "rg",
        "python",
        "python3",
        "node",
        "pytest",
        "bash",
        "sh",
        "zsh",
        "ls",
        "ps",
    }
)
_UV_RUN_VALUE_FLAGS = frozenset(
    {"--project", "--directory", "-C", "--python", "-p", "--with", "--with-editable", "--group", "--extra"}
)


def _split_top_level_shell_segments(cmd: str) -> list[str]:
    """按顶层 ``&&`` / ``||`` / ``;`` / ``\\n`` 切分命令，保留引号内完整文本。若出现顶层管道 ``|`` 返回空列表。"""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if cmd[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            if ch in (";", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
            if ch == "|":
                # 顶层管道（如 `frago ask ... | jq`）不是独立挂卡命令
                return []
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_shell_segment(segment: str) -> list[str]:
    """轻量引号感知分词并剥离单token外层引号。"""
    import shlex

    try:
        return shlex.split(segment)
    except ValueError:
        return [tok.strip("\"'") for tok in segment.split() if tok.strip("\"'")]


def _is_setup_only_segment(tokens: list[str]) -> bool:
    if not tokens:
        return True
    if all(_ENV_ASSIGN_TOKEN_RE.match(tok) for tok in tokens):
        return True
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_TOKEN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return True
    return tokens[idx] in _SETUP_ONLY_CMDS


def _unwrap_segment_command(tokens: list[str]) -> list[str]:
    """剥离前导环境变量赋值、`env` 与 `uv run [flags]` 包装，返回有效子命令 token 序列。"""
    idx = 0
    while idx < len(tokens) and (
        _ENV_ASSIGN_TOKEN_RE.match(tokens[idx]) or tokens[idx] == "env"
    ):
        idx += 1
    if idx >= len(tokens):
        return []
    if tokens[idx] == "uv" and idx + 1 < len(tokens) and tokens[idx + 1] == "run":
        idx += 2
        while idx < len(tokens) and tokens[idx].startswith("-"):
            flag = tokens[idx]
            idx += 1
            if flag in _UV_RUN_VALUE_FLAGS and idx < len(tokens) and not tokens[idx].startswith("-"):
                idx += 1
        if idx >= len(tokens):
            return []
    return tokens[idx:]


def _executable_basename(token: str) -> str:
    base = token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _segment_is_echo_or_test_wrapper(tokens: list[str]) -> bool:
    unwrapped = _unwrap_segment_command(tokens)
    if not unwrapped:
        return False
    return _executable_basename(unwrapped[0]) in _NON_ASK_ECHO_OR_TEST_CMDS


def _segment_is_standalone_ask(tokens: list[str]) -> bool:
    unwrapped = _unwrap_segment_command(tokens)
    if not unwrapped:
        return False
    exe = unwrapped[0]
    if not _FRAGO_EXEC_TOKEN_RE.match(exe):
        return False
    rest = unwrapped[1:]
    if not rest:
        return False
    if any(tok in ("-h", "--help", "--version") for tok in rest):
        return False
    if rest[0] == "ask":
        return True
    return len(rest) >= 2 and rest[0] == "app" and rest[1] == "ask"


def _is_standalone_ask_command(command: str) -> bool:
    """判断一段命令行是不是真实的 ``frago ask`` / ``frago app ask`` 挂卡调用。

    按顶层 ``&&`` / ``||`` / ``;`` / ``\\n`` 安全切分（忽略引号内运算符、拒绝顶层管道 ``|``）：
    - 允许前导目录切换/环境变量设置（如 ``cd /repo && frago app ask ...``、
      ``VAR=1 "frago" app ask ... || true``）与合法前置交付命令
      （如 ``frago agent attach --files '["/tmp/a.md"]' && frago app ask ...``）；
    - 若任一段命中 ``echo`` / ``printf`` / ``cat`` / ``grep`` / ``rg`` / ``python`` / ``node`` 等
      回显或测试校验脚手架，视为命令回显，返回 ``False``；
    - 其余情形只要任一可执行段为合法 ``frago [app] ask``（且无 ``-h``/``--help``/``--version``），返回 ``True``。
    """
    cmd = (command or "").strip()
    if not cmd:
        return False
    segments = _split_top_level_shell_segments(cmd)
    if not segments:
        return False
    found_ask = False
    for seg in segments:
        tokens = _tokenize_shell_segment(seg)
        if _is_setup_only_segment(tokens):
            continue
        if _segment_is_echo_or_test_wrapper(tokens):
            return False
        if _segment_is_standalone_ask(tokens):
            found_ask = True
    return found_ask


def _paired_tool_call(
    records: Sequence[UnifiedRecord | dict[str, Any]],
    index: int,
) -> UnifiedRecord | dict[str, Any] | None:
    """为 ``records[index]`` 这条 ``tool.result`` 找配对的 ``tool.call``。

    匹配优先级：``call_id`` 完全相同 → 同 ``group_id`` 的最近一条 → 紧邻的前序调用。
    找不到返回 ``None``（此时调用方退回「正文是否为规范独立组件输出」的保守判定）。
    """
    target = records[index]
    target_payload = _record_field(target, "payload") or {}
    if not isinstance(target_payload, dict):
        target_payload = {}
    target_call_id = target_payload.get("call_id")
    target_group = _record_field(target, "group_id")

    fallback: UnifiedRecord | dict[str, Any] | None = None
    for j in range(index - 1, -1, -1):
        cand = records[j]
        if _record_field(cand, "kind") != "tool.call":
            continue
        cand_payload = _record_field(cand, "payload") or {}
        if not isinstance(cand_payload, dict):
            cand_payload = {}
        if target_call_id and cand_payload.get("call_id") == target_call_id:
            return cand
        if fallback is None and (
            not target_group or _record_field(cand, "group_id") == target_group
        ):
            fallback = cand
    return fallback


def _tool_call_command(rec: UnifiedRecord | dict[str, Any]) -> str:
    """取出 ``tool.call`` 里的命令行原文（各家内核字段名不一，逐个兜）。"""
    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return ""
    args = payload.get("args")
    if isinstance(args, dict):
        for key in ("CommandLine", "command", "cmd"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val
    for key in ("command", "cmd"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _tool_call_ask_verdict(rec: UnifiedRecord | dict[str, Any]) -> bool | None:
    """这条 ``tool.call`` 是不是「挂了张待人回答的卡」的调用。

    返回三态：``True`` 是、``False`` 明确不是、``None`` 判不出（交给正文形状兜底）。
    命令行原文优先——它最能区分「独立 ask 调用」与「复合脚本里的校验用例」；没有命令行时
    退回工具名（部分内核与测试夹具直接用 ``{"tool": "ask"}`` 这种写法）。
    """
    command = _tool_call_command(rec)
    if command:
        return _is_standalone_ask_command(command)
    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return None
    for key in ("tool_name", "tool", "name"):
        name = payload.get(key)
        if isinstance(name, str) and name.strip():
            return name.strip().lower() in {"ask", "app_ask", "frago_ask"} or name.strip().lower().endswith(
                "_ask"
            )
    return None


#: 各家内核给工具输出套的元数据行：判「正文是否就是那一个组件输出」时不算内容。
_TOOL_OUTPUT_WRAPPER_RE = re.compile(
    r"^\s*(?:Created At|Completed At|Command exited with code|Command output|"
    r"Showing lines|Tool is running as a background task)\b.*$",
    re.MULTILINE,
)


def _body_is_bare_component_output(body: str) -> bool:
    """正文是否就是**规范独立的**组件输出（剥掉内核元数据后只剩那一个卡片 JSON）。

    真卡片由 ``frago ask`` 直接产出；命令回显（``ps aux`` 行、``=== CLI VALID TEST ===``
    分段日志、多条命令串联输出）在 JSON 之前还夹着别的输出行，据此排除。
    """
    if body.count('"frago_ui_component"') != 1:
        return False
    idx = body.find('"frago_ui_component"')
    start = body.rfind("{", 0, idx)
    if start < 0:
        return False
    try:
        obj, _ = json.JSONDecoder().raw_decode(body[start:])
    except json.JSONDecodeError:
        return False
    if not isinstance(obj, dict) or obj.get("frago_ui_component") != "decision-card":
        return False
    # JSON 之前：剥掉内核元数据行后应当什么都不剩；剩了就说明这是命令回显。
    prefix = _TOOL_OUTPUT_WRAPPER_RE.sub("", body[:start])
    return not prefix.strip()


def record_has_interactive_card(
    rec: UnifiedRecord | dict[str, Any],
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
) -> bool:
    """判断单条主会话记录是否包含交互卡（``answer-needed-by-human`` 或 ``decision-card``）。

    判据是「这张卡是不是挂给人类、等着人点选的」。``tool.result`` 里的卡片 JSON 有两类来路：
    真卡片（``frago ask`` 独立调用产出）与**命令回显**（校验用例、演示、复合脚本打印出来的
    卡片原文）。后者不是待答卡片——把它算成卡会让会话一直被闸门挡住（2026-11-13 实测：
    一条 CLI 校验回显把两条回传压了 3 小时 55 分）。故对 ``tool.result`` 先看配对的
    ``tool.call`` 是不是独立 ``ask`` 调用；配不上时退回「正文是否为规范独立组件输出」。

    ``records`` 为所在记录序列（可选）：给了才能回看配对调用，做上面那层判别。
    """
    agent_path = _record_field(rec, "agent_path") or []
    if agent_path:
        return False
    kind = _record_field(rec, "kind")
    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return False
    if kind == "agent.say":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return False
        if card_in(text):
            return True
        # 代码围栏里贴出来的示例 JSON 不是待人回答的卡：剥掉围栏内容后再判。
        return _has_ui_decision_card(_strip_markdown_code_fences(text))
    if kind == "tool.result" and payload.get("status") != "error":
        body = payload.get("body")
        if not isinstance(body, str) or not body.strip():
            return False
        if not _has_ui_decision_card(body):
            return False
        return _tool_result_is_live_card(rec, body, records)
    return False


def _strip_markdown_code_fences(text: str) -> str:
    """剥掉 Markdown 代码围栏（```...```）内的内容，用于排除「示例 JSON」误判。

    ``answer-needed-by-human`` 围栏块是**真卡片**，必须保留——它由 ``card_in`` 单独识别，
    走到这里时已经判过了。
    """
    if "```" not in text:
        return text
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _tool_result_is_live_card(
    rec: UnifiedRecord | dict[str, Any],
    body: str,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None,
) -> bool:
    """``tool.result`` 里的卡片 JSON 是否为「真的挂给人类」的那张。

    先按配对 ``tool.call`` 判：合法 ``ask`` 调用（含 ``frago agent attach ... && frago app ask ...``）
    → 只要正文里能解出合法 ``decision-card`` JSON 即判为真卡片（容忍前置命令的常规 stdout 行）；
    明确配到非 ask 或回显/测试脚本调用 → 判为回显，不算。
    配不上时（未给 ``records``、老记录缺 ``tool.call``、或跨窗口截断）退回裸组件正文形状判定。
    """
    if records is not None:
        index = next((i for i, r in enumerate(records) if r is rec), None)
        if index is not None:
            call = _paired_tool_call(records, index)
            if call is not None:
                verdict = _tool_call_ask_verdict(call)
                if verdict is not None:
                    if not verdict:
                        return False
                    return _has_ui_decision_card(body)
    return _body_is_bare_component_output(body)


def is_card_answer_record(rec: UnifiedRecord | dict[str, Any]) -> bool:
    """判断单条记录是不是人类点选交互卡发出的 ``【answer】`` 回复。"""
    agent_path = _record_field(rec, "agent_path") or []
    if agent_path:
        return False
    kind = _record_field(rec, "kind")
    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return False
    text: Any = None
    if kind == "user.say":
        if payload.get("command"):
            return False
        text = payload.get("text")
    elif kind == "context.inject" and payload.get("channel") == "queued_command":
        text = payload.get("body")
    return isinstance(text, str) and text.lstrip().startswith("【answer】")


def segment_main_turns(
    records: Sequence[UnifiedRecord | dict[str, Any]],
) -> list[list[UnifiedRecord | dict[str, Any]]]:
    """将主会话记录按「轮次」切分。

    切分规则：
    - 只看主会话记录（``agent_path == []``），忽略子 agent 内部记录。
    - 每一轮以一次完整的 assistant 回应（含 ``agent.say`` 或带交互卡的 ``tool.result``）为核心：
      - 当当前轮已经出现过 ``agent.say``，后续再遇到新的 ``user.say``、``context.inject``
        或属于不同 ``group_id`` 的非记账记录时，开启新一轮；
      - 当当前轮尚未出现 ``agent.say`` 但已包含工具或思考记录，若遇到新的 ``user.say`` 或
        hook 注入（``context.inject`` 且 ``source == "hook"``），也开启新一轮。
    - **静默与定时唤醒也要切轮**：若相邻两条记录之间隔了超过
      :data:`TURN_SILENCE_GAP_MS`，或当前轮里已经走过一段工具流、此刻又遇到一次定时唤醒
      （``schedule`` 族工具调用、后台任务通知），则把已攒下的那段收成一轮。没有这道切分时，
      一场「派发 Worker 后用定时器自问自答数小时」的会话会把全部内容算成一个巨型末轮，轮内
      一次误判（如把命令回显当卡片）就把队列闸门关死到最后，且无法被后续轮次冲掉。
    - 只保留至少包含一条实质回复或交互卡（非空 ``agent.say`` 或 ``record_has_interactive_card``）
      的轮次，因此末尾索引 ``-1`` 即为最后一轮实际内容会话。
    """
    turns: list[list[UnifiedRecord | dict[str, Any]]] = []
    current: list[UnifiedRecord | dict[str, Any]] = []
    current_has_say = False
    current_say_group: str | None = None
    current_has_assistant_step = False
    prev_ts: int | None = None

    def _close_current() -> None:
        nonlocal current, current_has_say, current_say_group, current_has_assistant_step
        if current:
            turns.append(current)
        current = []
        current_has_say = False
        current_say_group = None
        current_has_assistant_step = False

    for rec in records:
        agent_path = _record_field(rec, "agent_path") or []
        if agent_path:
            continue
        kind = str(_record_field(rec, "kind") or "")
        group_id = _record_field(rec, "group_id")
        payload = _record_field(rec, "payload") or {}

        if kind in _BOOKKEEPING_KINDS:
            if current:
                current.append(rec)
            continue

        # 定时唤醒是新一轮自查的起点：上一轮已经说过话之后，再出现一次定时唤醒就另起一段。
        # 这一条不能只挂在「还没说话」的分支下——事故现场那场会话的自查循环每轮都有回复，
        # 而同一次派发里所有记录的 group_id 相同，只按 group 判永远切不开。
        # 也不能无条件切：首次挂定时器是本轮内的一个动作，切了会把人的提问和它的回答剥开。
        if current_has_say and _is_async_wakeup_boundary(rec):
            _close_current()

        # 判断是否应该在此处切开新的一轮
        if current_has_say:
            same_group = bool(group_id and current_say_group and group_id == current_say_group)
            if not same_group:
                _close_current()
        elif current_has_assistant_step:
            is_new_boundary = kind == "user.say" or (
                kind == "context.inject"
                and isinstance(payload, dict)
                and payload.get("source") == "hook"
            )
            # 静默：这一轮还没说过话，却与上一段工具流隔了超过阈值的时间，说明 agent 早已
            # 停过一段（人没开口、定时器也没唤醒），不该再算同一轮。
            cur_ts = _record_ts_ms(rec)
            silent_gap = (
                prev_ts is not None
                and cur_ts is not None
                and cur_ts - prev_ts > TURN_SILENCE_GAP_MS
            )
            if is_new_boundary or silent_gap:
                _close_current()

        cur_ts = _record_ts_ms(rec)
        current.append(rec)
        if cur_ts is not None:
            prev_ts = cur_ts
        if _has_substantive_assistant_response(rec):
            current_has_say = True
            current_say_group = str(group_id) if group_id else None
            current_has_assistant_step = True
        elif kind in {"agent.say", "agent.think", "tool.call", "tool.result"}:
            current_has_assistant_step = True

    if current:
        turns.append(current)

    # 过滤出真正构成了实际会话轮次的段（含非空 assistant response 文本或含交互卡）
    valid_turns = [
        turn
        for turn in turns
        if any(
            _has_substantive_assistant_response(r) or record_has_interactive_card(r, records)
            for r in turn
        )
    ]
    return valid_turns


_RELAY_PREFIX_FOR_REPLY = "【frago team】"


def _strip_leading_async_callbacks_for_reply(text: str) -> tuple[str, bool]:
    stripped = text.lstrip()
    if not stripped.startswith("<frago-async-callbacks"):
        return text, False
    end_tag = "</frago-async-callbacks>"
    idx = stripped.rfind(end_tag)
    if idx < 0:
        return "", True
    return stripped[idx + len(end_tag) :].strip(), True


def is_human_reply_record(rec: UnifiedRecord | dict[str, Any]) -> bool:
    """判断单条记录是否为主会话人类答复（交互卡 ``【answer】`` 或非命令本机主人发言 ``user.say``）。

    自动排除纯异步回调注入（``<frago-async-callbacks>``）与结对队友中继（``【frago team】``），
    与 ``decision_send_guard`` 保持全仓唯一真源口径。
    """
    agent_path = _record_field(rec, "agent_path") or []
    if agent_path:
        return False
    if is_card_answer_record(rec):
        return True
    if _record_field(rec, "kind") != "user.say":
        return False
    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict) or payload.get("command"):
        return False
    from frago.server.services import session_observer

    spoken = session_observer.spoken_text(payload)
    if spoken is None:
        return False
    remainder, had_callbacks = _strip_leading_async_callbacks_for_reply(spoken)
    if had_callbacks and not remainder:
        return False
    effective = remainder if remainder else spoken.strip()
    return bool(effective) and not effective.startswith(_RELAY_PREFIX_FOR_REPLY)


_is_human_reply_record = is_human_reply_record


def _extract_record_card_detail(rec: UnifiedRecord | dict[str, Any]) -> dict[str, Any] | None:
    """从单条已判定为交互卡的记录提取结构化决策卡详情。"""
    from frago.decision_inbox.card_parser import extract_decision_card_detail

    payload = _record_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return None
    text_candidates: list[str] = []
    if isinstance(payload.get("body"), str):
        text_candidates.append(payload["body"])
    if isinstance(payload.get("text"), str):
        text_candidates.append(payload["text"])
    content = payload.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                text_candidates.append(block["text"])
    elif isinstance(content, str):
        text_candidates.append(content)
    for txt in reversed(text_candidates):
        detail = extract_decision_card_detail(txt)
        if detail is not None:
            return detail
    return None


def extract_trailing_unanswered_cards(
    records: Sequence[UnifiedRecord | dict[str, Any]],
) -> list[UnifiedRecord | dict[str, Any]]:
    """按物理序（从早到晚）返回主会话末尾尚未被人类答复的全部交互决策卡记录列表。"""
    unanswered: list[UnifiedRecord | dict[str, Any]] = []
    for rec in records:
        if _record_field(rec, "agent_path") or []:
            continue
        if is_human_reply_record(rec):
            unanswered.clear()
            continue
        if record_has_interactive_card(rec, records):
            unanswered.append(rec)
    return unanswered


def extract_trailing_unanswered_card_summary(
    records: Sequence[UnifiedRecord | dict[str, Any]],
) -> dict[str, Any] | None:
    """提取主会话末轮未答交互卡的唯一真源合并摘要（多卡合并为 1 条，锚定最早未答卡）。

    返回字段在保留最早未答卡全部 ``extract_decision_card_detail`` 键的基础上，附加：
    - ``card_created_at``：最早一张未答卡记录自身的真实落盘 UNIX 秒级时间戳（防补充文本/日志漂移）；
    - ``card_record_id``：最早一张未答卡记录 ID；
    - ``card_record_ids``：末轮全部有效未答卡记录 ID 列表（从早到晚）；
    - ``pending_card_count``：末轮合并的未答交互卡总数（>= 1）。
    """
    unanswered = extract_trailing_unanswered_cards(records)
    if not unanswered:
        return None
    parsed: list[tuple[UnifiedRecord | dict[str, Any], dict[str, Any]]] = []
    for rec in unanswered:
        detail = _extract_record_card_detail(rec)
        if detail is not None:
            parsed.append((rec, detail))
    if not parsed:
        return None
    earliest_rec, earliest_detail = parsed[0]
    raw_ts = _record_ts_ms(earliest_rec)
    card_created_at: float | None = None
    if raw_ts is not None and raw_ts > 0:
        card_created_at = (raw_ts / 1000.0) if raw_ts > 1e11 else float(raw_ts)
    earliest_id = str(_record_field(earliest_rec, "id") or "").strip() or None
    all_ids = [
        rid
        for r, _ in parsed
        if (rid := str(_record_field(r, "id") or "").strip())
    ]
    return {
        **earliest_detail,
        "card_created_at": card_created_at,
        "card_record_id": earliest_id,
        "card_record_ids": all_ids,
        "pending_card_count": len(parsed),
    }


def has_interactive_card_in_tail_turns(
    records: Sequence[UnifiedRecord | dict[str, Any]],
    *,
    window: int = TAIL_TURN_WINDOW,
) -> bool:
    """检查最后一轮实际内容会话（默认 ``window=1``）中是否存在未作答的交互卡。

    与 :func:`frago.server.services.session_observer.records_have_trailing_unanswered_card`
    保持同源：若最后有效轮次之后（或同轮卡片之后）已出现主会话人类答复（``is_card_answer_record``
    或非命令 ``user.say``），立即返回 ``False``，消除答复落盘至助手吐出首句正文间的短时口径分裂。
    """
    turns = segment_main_turns(records)
    if not turns:
        return False
    tail_turns = turns[-window:] if window > 0 else turns
    has_unanswered_card = False
    for turn in tail_turns:
        for rec in turn:
            if record_has_interactive_card(rec, records):
                has_unanswered_card = True
            elif has_unanswered_card and _is_human_reply_record(rec):
                has_unanswered_card = False
    if not has_unanswered_card:
        return False
    last_turn_end = turns[-1][-1]
    for rec in reversed(records):
        if rec is last_turn_end:
            break
        if _is_human_reply_record(rec):
            return False
    return True


def detect_stop_turn_id(
    records: Sequence[UnifiedRecord | dict[str, Any]],
) -> str | None:
    """检测会话末尾是否已经出现完成的 stop 轮次（最后一轮必须是实际内容如 assistant response 文本），返回该轮末尾实质记录的 ``id``。

    若会话还没有任何记录，或者最后一条实质记录是用户发言 / 正在执行中的工具调用（说明新一轮
    还没产完 stop 轮次的回复），返回 ``None``。
    """
    last_substantive: UnifiedRecord | dict[str, Any] | None = None
    for rec in records:
        agent_path = _record_field(rec, "agent_path") or []
        if agent_path:
            continue
        kind = str(_record_field(rec, "kind") or "")
        if kind in _BOOKKEEPING_KINDS:
            continue
        if kind == "context.inject":
            payload = _record_field(rec, "payload") or {}
            # 排队中的插话尚未执行完
            if (
                isinstance(payload, dict)
                and payload.get("channel") == "queued_command"
                and payload.get("queue_state") == "pending"
            ):
                last_substantive = rec
            continue
        last_substantive = rec

    if last_substantive is None:
        return None
    if _has_substantive_assistant_response(last_substantive) or record_has_interactive_card(
        last_substantive, records
    ):
        rec_id = _record_field(last_substantive, "id")
        return str(rec_id) if rec_id else "stop"
    return None


# ── 会话运行态判定与自动注入 ────────────────────────────────────────


def _get_ontology_error_settled_ts(
    session_id: str,
    *,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
) -> float | None:
    """若本体层已将该会话收口为 ``error`` 且其后无新轮次写入，返回收口时间戳（秒）。"""
    sid = (session_id or "").strip()
    if not sid:
        return None
    try:
        from frago.session.service import get_default_session_service

        rec = get_default_session_service().get_session(sid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取会话本体 error 收口态失败（session=%s）：%s", sid, exc)
        return None
    if rec is None or str(getattr(rec, "lifecycle_state", "") or "").lower() != "error":
        return None
    updated_at = float(getattr(rec, "updated_at", 0.0) or 0.0)

    if records is None:
        try:
            from frago.session import record_reader

            records = record_reader.read_records(sid, tail=True, limit=20)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取会话末轮记录核对 error 收口态失败（session=%s）：%s", sid, exc)
            records = []

    for r in reversed(records):
        if _record_field(r, "agent_path") or []:
            continue
        kind = str(_record_field(r, "kind") or "")
        if kind in _BOOKKEEPING_KINDS:
            continue
        ts_ms = _record_ts_ms(r)
        if ts_ms is not None and (ts_ms / 1000.0) > updated_at + 1.0:
            return None
        break
    return updated_at


_interrupt_in_progress: set[str] = set()
_STALE_SUSPEND_HEAL_GRACE_S = 3.0


def mark_interrupt_in_progress(session_id: str, active: bool) -> None:
    """标记会话当前是否正在执行打断重注入（在途期间严禁提前解挂抢跑）。"""
    sid = (session_id or "").strip()
    if not sid:
        return
    with _locks_guard:
        if active:
            _interrupt_in_progress.add(sid)
        else:
            _interrupt_in_progress.discard(sid)


def is_interrupt_in_progress(session_id: str) -> bool:
    sid = (session_id or "").strip()
    if not sid:
        return False
    with _locks_guard:
        return sid in _interrupt_in_progress


def _sync_ontology_interrupt_resumed(session_id: str, epoch: int) -> None:
    try:
        from frago.session.service import get_default_session_service

        onto_svc = get_default_session_service()
        rec = onto_svc.store.get_session(session_id)
        if rec is not None and rec.queue_suspended:
            onto_svc.store.commit_interrupt_resumed(
                session_id,
                expected_abort_epoch=max(int(rec.abort_epoch or 0), int(epoch or 0)),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("同步本体中断解挂态失败（session=%s, epoch=%s）：%s", session_id, epoch, exc)


def heal_stale_queue_suspension(session_id: str, *, grace_s: float = _STALE_SUSPEND_HEAL_GRACE_S) -> bool:
    """空闲态自愈解挂（PM-RELEASE-20261204-QUEUE-SUSPEND-HEAL-1）：

    当队列仍停留在 ``queue_suspended=True``，但本进程已无在途打断、会话已彻底回到空闲态、
    且挂起时间已超过安全宽限期时，自动解除残留挂起态，防止排队任务永久卡死。
    """
    sid = (session_id or "").strip()
    if not sid or is_interrupt_in_progress(sid):
        return False
    ctrl = get_queue_control_state(sid)
    if not ctrl.get("queue_suspended"):
        return False
    if is_circuit_breaker_block_reason(ctrl.get("block_reason")):
        return False
    if is_session_busy(sid):
        return False
    st = _read_queue_state(queue_dir(sid))
    suspended_at_ms = st.get("suspended_at_ms")
    if isinstance(suspended_at_ms, (int, float)) and suspended_at_ms > 0:
        elapsed_s = (time.time() * 1000.0 - float(suspended_at_ms)) / 1000.0
        if elapsed_s < max(0.0, float(grace_s)):
            return False
    resumed = resume_queue(sid, abort_epoch=int(ctrl.get("abort_epoch") or 0), block_reason=None)
    _sync_ontology_interrupt_resumed(sid, int(resumed.get("abort_epoch") or 0))
    logger.warning(
        "[workbench_queue] 自愈解除残留 queue_suspended 挂起态（session=%s, epoch=%s）",
        sid,
        resumed.get("abort_epoch"),
    )
    return True


def clear_wedged_inject_state(
    session_id: str,
    *,
    allow_clear_circuit_breaker: bool = False,
) -> None:
    """清理死锁会话遗留的跨进程注入锁、未完成 inflight 标记与残留瞬时挂起态，绝不重放卡死指令。

    故障熔断挂起（``submit_view_drifted`` / ``queue_retry_circuit_open``）默认保留，
    仅当调用方在显式重置/恢复流程中传入 ``allow_clear_circuit_breaker=True`` 时一并清理。
    """
    sid = (session_id or "").strip()
    if not sid:
        return
    was_suspended = False
    epoch = 0
    items: list[dict[str, Any]] = []
    ctrl_snapshot: dict[str, Any] | None = None
    with _lock_for(sid):
        _injecting_sessions.discard(sid)
        _last_injected_turn.pop(sid, None)
        directory = queue_dir(sid)
        st = _read_queue_state(directory)
        changed = False
        for k in ("injecting_pid", "injecting_started_at_ms", "inflight_item_id", "inflight_job_id"):
            if k in st:
                st.pop(k, None)
                changed = True
        is_circuit = is_circuit_breaker_block_reason(st.get("block_reason"))
        if not is_circuit or allow_clear_circuit_breaker:
            if "suspended_at_ms" in st:
                st.pop("suspended_at_ms", None)
                changed = True
            if st.get("queue_suspended"):
                st["queue_suspended"] = False
                st.pop("block_reason", None)
                was_suspended = True
                changed = True
            if allow_clear_circuit_breaker and _clear_retry_ledger_locked(st):
                changed = True
        try:
            epoch = int(st.get("abort_epoch") or 0)
        except (TypeError, ValueError):
            epoch = 0
        if changed:
            if was_suspended:
                _bump_queue_rev_locked(directory, st)
            else:
                _write_queue_state(directory, st)
        data = read_queue(directory)
        items = list(data["items"])
        if was_suspended:
            ctrl_snapshot = _build_ctrl_snapshot_locked(sid, st, items)
        if not items:
            unregister_active_queue_session(sid)
    if was_suspended:
        _sync_ontology_interrupt_resumed(sid, epoch)
        _emit_queue_update(sid, items, ctrl=ctrl_snapshot)


def _has_live_cli_process(session_id: str) -> bool | None:
    """轻量探测本机是否仍有命令行携带 ``session_id`` 的活跃非 frago CLI 进程。

    返回 ``True`` 表示检测到活进程；``False`` 表示明确未检测到；
    平台不支持或探测异常时返回 ``None``（调用方保守回退，不做无证据放行）。
    """
    sid = (session_id or "").strip()
    if not sid or os.name != "posix":
        return None
    try:
        import subprocess

        proc = subprocess.run(
            ["ps", "-eo", "pid=,args="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        my_pid = os.getpid()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line or sid not in line:
                continue
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid == my_pid:
                continue
            cmd = parts[1].strip()
            if cmd.startswith("frago ") or " frago " in cmd or cmd == "frago":
                continue
            return True
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("探测本机活跃 CLI 进程失败（session=%s）：%s", sid, exc)
        return None


def _is_session_physically_dead(session_id: str) -> bool:
    """在已确认无托管 tmux 终端的前提下，交叉核验该会话物理上是否已无存活进程。

    1. 若会话本体明确登记 ``origin == "web"``（WebUI 托管会话必须经 tmux 承载），
       且前序热池与 tmux 探针均确认不存在，直接判定物理已退出；
    2. 否则回退到本机进程表探测，确认无携带 ``session_id`` 的活跃 CLI 进程。
    """
    try:
        from frago.session.service import get_default_session_service

        rec = get_default_session_service().get_session(session_id)
        if rec is not None and str(getattr(rec, "origin", "") or "").strip().lower() == "web":
            return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取会话本体 origin 核验物理存活失败（session=%s）：%s", session_id, exc)
    live = _has_live_cli_process(session_id)
    return live is False


def _dead_session_stop_anchor(
    session_id: str,
    records: Sequence[UnifiedRecord | dict[str, Any]],
) -> str | None:
    """若会话物理终端已不存在且记录非空，取末尾非记账记录作为可出队锚点。"""
    try:
        from frago.server.services import tmux_sessions_service as tsvc

        if tsvc.find_for_session(session_id) is not None:
            return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("探测托管 tmux 会话确认停止锚点失败（session=%s）：%s", session_id, exc)
        return None
    if not _is_session_physically_dead(session_id):
        return None
    for idx in range(len(records) - 1, -1, -1):
        r = records[idx]
        if _record_field(r, "agent_path") or []:
            continue
        kind = str(_record_field(r, "kind") or "")
        if kind in _BOOKKEEPING_KINDS:
            continue
        rec_id = _record_field(r, "id") or _record_field(r, "record_id") or _record_ts_ms(r) or idx
        return f"dead-session:{rec_id}"
    return None


def is_session_busy(
    session_id: str,
    *,
    open_tmux_names: set[str] | None = None,
) -> bool:
    """判断这场会话此刻是否正在运行（未 stop）。

    综合三层信号：
    1. CoreAgent 常驻进程状态（``coreagent_runner.busy``）或 UI 会话池状态；
    2. tmux 窗格实时忙碌信号（spinner、``running stop hook``、``esc to interrupt`` 等）；
    3. 会话转录文件 / 存储层的轮次完成探针（``evaluate_file`` / ``latest_turn``）。

    可选 ``open_tmux_names`` 允许批量调用方（如 ``reconcile`` / 队列巡检）复用单次
    ``tmux list-sessions`` 快照，避免对已不在活 tmux 里的会话逐一 fork 子进程。
    """
    from frago.agent_driver.tmux_session import tmux_name_for
    from frago.server.services import coreagent_runner
    from frago.session import (
        codex_store,
        coreagent_store,
        opencode_store,
        record_reader,
        transcript_completion,
    )
    from frago.session.adapters.claude_code_records import find_session_file

    if session_id in _injecting_sessions:
        return True

    family = record_reader.detect_family(session_id)
    if family == "coreagent":
        if coreagent_runner.busy(session_id):
            return True
        if _get_ontology_error_settled_ts(session_id) is not None:
            return False
        try:
            path = coreagent_store.find_session_file(session_id)
            if path is not None and path.is_file():
                verdict = transcript_completion.evaluate_file(path)
                if verdict is not None and not verdict.done:
                    return True
        except Exception:  # noqa: BLE001
            logger.warning("检查转录完成态失败（session=%s）", session_id, exc_info=True)
        return False

    # 检查 UI 会话池：若热池状态因上一轮 180s 超时滞留在 busy / timed_out，
    # 交由权威探针自愈入口 reconcile_pooled_session_idle 交叉核验（活跃驱动中或真实未完成仍返回忙，
    # 真实已完成且终端空闲则自愈复位为 idle 并放行，避免巡检被过期内存态永久挡在门外）。
    try:
        from frago.server.services.ui_session_runner import (
            get_runner,
            reconcile_pooled_session_idle,
        )

        runner = get_runner()
        pooled = runner._pool.peek(session_id)
        if (
            pooled is not None
            and getattr(pooled, "status", None) in ("busy", "timed_out")
            and not reconcile_pooled_session_idle(pooled)
        ):
            return True
    except Exception:  # noqa: BLE001
        pass

    # 若协调器已将卡死会话收口为本体 error 且之后无新轮次，不再被旧死锁屏或未闭合转录锁死。
    if _get_ontology_error_settled_ts(session_id) is not None:
        return False

    # 检查 tmux 窗格是否仍在忙碌（包括正在跑 stop hook）
    link = None
    tmux_probe_ok = False
    expected_tmux_name = tmux_name_for(session_id)
    if open_tmux_names is not None and expected_tmux_name not in open_tmux_names:
        tmux_probe_ok = True
        link = None
    else:
        try:
            from frago.server.services import tmux_sessions_service as tsvc

            link = tsvc.find_for_session(session_id)
            tmux_probe_ok = True
            if link is not None and link.busy:
                return True
        except Exception:  # noqa: BLE001
            pass

    # 若托管 tmux 终端明确不存在，且交叉核验确认本机已无该会话的存活进程，
    # 说明物理终端已经退出，绝不可再被历史转录末尾的未闭合后台任务或未收尾轮次锁死为假忙碌。
    if tmux_probe_ok and link is None and _is_session_physically_dead(session_id):
        return False

    # 检查各家转录文件的完成度（verdict 为 None 表示无法仅凭转录裁决忙闲，
    # 不抛异常退化，由前序池/窗格忙探针把关真忙态，并交下游读屏信号二次确认）
    try:
        if family == "claude-code":
            path = find_session_file(session_id)
            if path is not None and path.is_file():
                verdict = transcript_completion.evaluate_file(path)
                if verdict is None:
                    logger.debug("转录完成态未确定（session=%s, family=%s）", session_id, family)
                elif not verdict.done:
                    return True
        elif family == "codex":
            path = codex_store.find_rollout(session_id)
            if path is not None and path.is_file():
                verdict = codex_store.latest_turn(session_id)
                if verdict is None:
                    logger.debug("转录完成态未确定（session=%s, family=%s）", session_id, family)
                elif not verdict.done:
                    return True
        elif family == "opencode":
            verdict = opencode_store.latest_turn(session_id)
            if verdict is None:
                logger.debug("转录完成态未确定（session=%s, family=%s）", session_id, family)
            elif not verdict.done:
                return True
        elif family == "agy":
            from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

            verdict = get_kernel_session_adapter("agy").probe_turn_completion(session_id)
            if verdict is None or getattr(verdict, "unknown", False):
                logger.debug("转录完成态未确定（session=%s, family=%s）", session_id, family)
            elif not verdict.done:
                return True
    except Exception:  # noqa: BLE001
        logger.warning("检查转录完成态失败（session=%s）", session_id, exc_info=True)

    return False


def get_queue_atomic_snapshot(
    session_id: str,
    *,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
    readonly: bool = False,
    open_tmux_names: set[str] | None = None,
    evaluate_state: bool = True,
) -> dict[str, Any]:
    """在同一锁临界区内一次性原子读取队列条目、单调 ``queue_rev`` 与门控状态（零 TOCTOU）。

    - ``readonly=True``：仅持进程内线程锁且绝不创建目录或 ``.lock`` 文件（供 ``POST /reconcile`` 使用）；
    - ``readonly=False``：持 ``_lock_for(session_id)`` 跨进程排他锁（供 HTTP 路由使用）。
    """
    from frago.server.services.ui_session_runner import _accepts_kw
    from frago.session import record_reader

    lock_cm = _thread_lock_for(session_id) if readonly else _lock_for(session_id)
    with lock_cm:
        directory = queue_dir(session_id)
        if readonly and not (directory / QUEUE_FILENAME).is_file():
            raw_items: list[dict[str, Any]] = []
        else:
            raw_items = list(read_queue(directory)["items"])
        persisted_state = _read_queue_state(directory)
        ctrl = _ctrl_from_persisted_locked(session_id, persisted_state)
        public_items = [_public_item(it) for it in raw_items]

        if not evaluate_state:
            return {
                "items": public_items,
                "queue_suspended": bool(ctrl["queue_suspended"]),
                "abort_epoch": int(ctrl["abort_epoch"]),
                "queue_rev": int(ctrl["queue_rev"]),
                "block_reason": ctrl["block_reason"],
            }

        busy = (
            is_session_busy(session_id, open_tmux_names=open_tmux_names)
            if open_tmux_names is not None and _accepts_kw(is_session_busy, "open_tmux_names")
            else is_session_busy(session_id)
        )
        recs = records
        if recs is None:
            try:
                recs = record_reader.read_records(session_id, tail=True, limit=200)
            except Exception as exc:  # noqa: BLE001
                logger.warning("评估队列状态读取会话记录失败（session=%s）：%s", session_id, exc)
                recs = []

        stop_turn_id = detect_stop_turn_id(recs)
        if stop_turn_id is None and not busy:
            error_ts = _get_ontology_error_settled_ts(session_id, records=recs)
            if error_ts is not None:
                stop_turn_id = f"error-settled:{int(error_ts * 1000)}"
            elif recs:
                dead_anchor = _dead_session_stop_anchor(session_id, recs)
                if dead_anchor is not None:
                    stop_turn_id = dead_anchor

        persisted_turn = persisted_state.get("last_injected_turn")
        cross_injecting = _is_cross_process_injecting(session_id, persisted_state)
        queue_suspended = bool(ctrl["queue_suspended"])
        abort_epoch = int(ctrl["abort_epoch"])
        session_stopped = (not busy) and (stop_turn_id is not None) and (not cross_injecting)
        blocked_by_card = has_interactive_card_in_tail_turns(recs, window=TAIL_TURN_WINDOW)
        head_is_card_answer = False
        if blocked_by_card and raw_items:
            try:
                head_text = str(raw_items[0].get("text") or "")
                head_is_card_answer = head_text.lstrip().startswith("【answer】")
            except Exception as exc:  # noqa: BLE001
                logger.warning("检测队首卡片回复前缀失败（session=%s）：%s", session_id, exc)
                head_is_card_answer = False
        effective_blocked_by_card = blocked_by_card and not head_is_card_answer
        already_injected_this_turn = stop_turn_id is not None and (
            _last_injected_turn.get(session_id) == stop_turn_id
            or persisted_turn == stop_turn_id
        )
        if queue_suspended:
            block_reason: str | None = ctrl["block_reason"] or "queue_suspended"
        elif effective_blocked_by_card:
            block_reason = "pending_decision_card"
        elif cross_injecting:
            block_reason = "inject_locked"
        elif busy or (bool(recs) and not session_stopped):
            block_reason = "running"
        else:
            block_reason = None

        can_inject = (
            session_stopped
            and not queue_suspended
            and not effective_blocked_by_card
            and not already_injected_this_turn
            and not cross_injecting
        )
        return {
            "items": public_items,
            "busy": bool(busy),
            "session_stopped": session_stopped,
            "stop_turn_id": stop_turn_id,
            "blocked_by_card": blocked_by_card,
            "effective_blocked_by_card": effective_blocked_by_card,
            "head_is_card_answer": head_is_card_answer,
            "can_inject": can_inject,
            "has_records": bool(recs),
            "injecting": cross_injecting,
            "queue_suspended": queue_suspended,
            "abort_epoch": abort_epoch,
            "queue_rev": int(ctrl.get("queue_rev") or 0),
            "block_reason": block_reason,
        }


def drain_queue_atomic(session_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """在单次后台线程调用内执行同步出队尝试并获取原子队列快照，消除路由层二次读盘 TOCTOU。"""
    outcome = try_auto_inject(session_id, sync=True)
    snap = get_queue_atomic_snapshot(session_id, evaluate_state=False)
    return outcome, snap["items"], snap


def evaluate_queue_state(
    session_id: str,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
    *,
    readonly: bool = False,
    open_tmux_names: set[str] | None = None,
) -> dict[str, Any]:
    """评估当前会话是否满足队列自动注入条件。

    返回字典包含：
    - ``session_stopped``: 会话进程/窗格是否已停止且出现了 stop 轮次
    - ``stop_turn_id``: 检测到的末尾 stop 轮次记录 ID（未出现时为 ``None``）
    - ``blocked_by_card``: ``[end, end-5]`` 轮内是否存在交互卡
    - ``can_inject``: 当且仅当 ``session_stopped and not blocked_by_card`` 且未在同一轮重复注入时为真
    """
    snap = get_queue_atomic_snapshot(
        session_id,
        records=records,
        readonly=readonly,
        open_tmux_names=open_tmux_names,
        evaluate_state=True,
    )
    snap.pop("items", None)
    snap.pop("busy", None)
    return snap


def _sync_dispatch_job_delivering(job_id: str) -> None:
    try:
        from frago.session.async_dispatch import load_dispatch_job, record_callback_delivery_outcome

        job = load_dispatch_job(job_id)
        if job is not None and job.delivery_state == "queued":
            # 契约要求调用方注入「从持久化派发单上读到的当前态」：本体层已恢复纯函数、
            # 不自己读盘，不注入就等于判据不成立、动作被拒——而下面的宽 except 会把
            # 这次拒绝静默吞掉，派发单就永远停在 queued。
            record_callback_delivery_outcome(
                job_id,
                from_state="queued",
                to_state="delivering",
                prior_delivery_state=job.delivery_state,
            )
    except Exception:
        logger.debug("Failed to advance dispatch job %s to delivering", job_id, exc_info=True)


def _sync_dispatch_job_delivered_and_finalize(job_id: str) -> None:
    try:
        from frago.session.async_dispatch import (
            finalize_dispatch_job,
            load_dispatch_job,
            record_callback_delivery_outcome,
        )

        job = load_dispatch_job(job_id)
        if job is None:
            return
        if job.delivery_state == "queued":
            record_callback_delivery_outcome(
                job_id,
                from_state="queued",
                to_state="delivering",
                prior_delivery_state=job.delivery_state,
            )
            job = load_dispatch_job(job_id)
        if job is not None and job.delivery_state == "delivering":
            record_callback_delivery_outcome(
                job_id,
                from_state="delivering",
                to_state="delivered",
                prior_delivery_state=job.delivery_state,
            )
            job = load_dispatch_job(job_id)
        if (
            job is not None
            and job.delivery_state == "delivered"
            and getattr(job, "exit_code", None) is not None
        ):
            target_status = "completed" if job.exit_code == 0 else "failed"
            finalize_dispatch_job(
                job_id,
                exit_code=job.exit_code,
                delivery_state="delivered",
                job_status=target_status,
                prior_delivery_state=job.delivery_state,
            )
    except Exception:
        logger.debug("Failed to finalize dispatch job %s on delivery", job_id, exc_info=True)


def _sync_dispatch_job_queued_on_failure(job_id: str, reason: str) -> None:
    try:
        from frago.session.async_dispatch import load_dispatch_job, record_callback_delivery_outcome

        job = load_dispatch_job(job_id)
        if job is not None and job.delivery_state == "delivering":
            record_callback_delivery_outcome(
                job_id,
                from_state="delivering",
                to_state="queued",
                reason=reason,
                prior_delivery_state=job.delivery_state,
            )
    except Exception:
        logger.debug("Failed to rollback dispatch job %s to queued", job_id, exc_info=True)


def _send_prompt(session_id: str, prompt: str, cwd_hint: str | None) -> bool:
    """向目标会话投喂消息，并确认消息已被目标会话接收并落入会话记录；绝不等待整轮思考回答结束。

    返回 True 表示已成功落盘送达；返回 False 表示未就绪或未进入会话记录（且输入区已清空残留）。
    """
    if _sender_override is not None:
        res = _sender_override(session_id, prompt, cwd_hint)
        return bool(res is None or res)

    # 测试要替换投递行为，走上面那个显式注入点 ``_sender_override``。
    #
    # **这里从前还有一条「探测自己是不是被 mock 了」的分支**：比较 ``session_send.send``
    # 与 import 期记下的原函数是不是同一个对象，不是就走打桩路径。那是生产代码在运行时
    # 辨认自己有没有被替换过——单测残留一次 monkeypatch、某个装饰器包了一层、热重载换了
    # 个函数对象，生产行为就会静默切到另一条路上，而且没有任何地方报错。
    from frago.server.services import session_send
    from frago.session import record_reader

    # 读取投喂前的记录基线，供 landed 检测
    initial_records = record_reader.read_records(session_id, tail=True, limit=10)
    initial_count = len(initial_records)
    initial_last_id = initial_records[-1].id if initial_records else None

    def _landed() -> bool:
        new_records = record_reader.read_records(session_id, tail=True, limit=10)
        if len(new_records) > initial_count:
            return True
        if new_records and new_records[-1].id != initial_last_id:
            return True
        clean_prompt = prompt.strip()
        for rec in reversed(new_records):
            if rec.kind in ("user.say", "user_input"):
                text = (
                    (rec.payload or {}).get("text", "")
                    if isinstance(rec.payload, dict)
                    else str(rec.payload or "")
                )
                if clean_prompt and (clean_prompt in text or text in clean_prompt):
                    return True
        return False

    from frago.server.services.ui_session_runner import _accepts_kw

    send_kwargs: dict[str, Any] = {"landed": _landed}
    if _accepts_kw(session_send.send_when_idle, "propagate_hard_error"):
        send_kwargs["propagate_hard_error"] = True
    status = session_send.send_when_idle(session_id, prompt, **send_kwargs)
    return status == "landed"


def bump_turn_seq(session_id: str) -> int:
    """Increment and return the monotonic ``turn_seq`` for ``session_id`` and cancel stale settle timers."""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return 0
    with _locks_guard:
        next_seq = _active_turn_seq.get(clean_sid, 0) + 1
        _active_turn_seq[clean_sid] = next_seq
        timer = _settle_timers.pop(clean_sid, None)
    if timer is not None:
        timer.cancel()
    return next_seq


def sync_turn_seq(session_id: str, seq: int) -> int:
    """Idempotently advance ``turn_seq`` to at least ``seq`` and cancel stale settle timers if advanced."""
    clean_sid = str(session_id or "").strip()
    target_seq = max(0, int(seq))
    if not clean_sid or target_seq <= 0:
        return current_turn_seq(clean_sid)
    timer = None
    with _locks_guard:
        cur = _active_turn_seq.get(clean_sid, 0)
        if target_seq > cur:
            _active_turn_seq[clean_sid] = target_seq
            cur = target_seq
            timer = _settle_timers.pop(clean_sid, None)
    if timer is not None:
        timer.cancel()
    return cur


def current_turn_seq(session_id: str) -> int:
    """Return the latest active ``turn_seq`` observed for ``session_id``."""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return 0
    with _locks_guard:
        return _active_turn_seq.get(clean_sid, 0)


def try_auto_inject(
    session_id: str,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
    *,
    sync: bool = False,
    expected_turn_seq: int | None = None,
    expected_abort_epoch: int | None = None,
) -> dict[str, Any]:
    """若满足自动注入条件且队列非空，弹出最早的一条消息并注入会话。

    ``sync=True`` 时在当前线程直接完成投喂（秒级返回确认，不等待整轮回答）；默认在后台线程投喂。
    """
    if expected_turn_seq is not None and int(expected_turn_seq) < current_turn_seq(session_id):
        logger.info(
            "拦截旧轮次迟到的自动注入回调（session=%s event_turn_seq=%s current_turn_seq=%s）",
            session_id,
            expected_turn_seq,
            current_turn_seq(session_id),
        )
        return {
            "injected": False,
            "reason": "stale_turn_seq",
            "item": None,
            "session_stopped": False,
            "can_inject": False,
        }
    cur_epoch_fast = current_abort_epoch(session_id)
    if expected_abort_epoch is not None and int(expected_abort_epoch) < cur_epoch_fast:
        logger.info(
            "拦截旧打断纪元的自动注入回调（session=%s expected_abort_epoch=%s current_abort_epoch=%s）",
            session_id,
            expected_abort_epoch,
            cur_epoch_fast,
        )
        return {
            "injected": False,
            "reason": "stale_abort_epoch",
            "item": None,
            "session_stopped": False,
            "can_inject": False,
            "abort_epoch": cur_epoch_fast,
        }
    inject_fd: int | None = None
    guard_token: int | None = None
    with _lock_for(session_id):
        raw_items = list_raw_queue(session_id)
        if any(
            it.get("job_id")
            or (isinstance(it.get("prompt"), str) and "<frago-async-callback" in it["prompt"])
            for it in raw_items
        ):
            with contextlib.suppress(Exception):
                from frago.session.async_dispatch import strip_callback_inbox_owned_queue_items

                if strip_callback_inbox_owned_queue_items(session_id):
                    raw_items = list_raw_queue(session_id)
        if not raw_items:
            return {"injected": False, "reason": "empty", "item": None}

        ctrl = get_queue_control_state(session_id)
        if expected_abort_epoch is not None and int(expected_abort_epoch) < int(ctrl["abort_epoch"]):
            return {
                "injected": False,
                "reason": "stale_abort_epoch",
                "item": None,
                "session_stopped": False,
                "can_inject": False,
                "queue_suspended": ctrl["queue_suspended"],
                "abort_epoch": ctrl["abort_epoch"],
                "block_reason": ctrl["block_reason"],
            }

        state = evaluate_queue_state(session_id, records=records)
        if state.get("queue_suspended") and heal_stale_queue_suspension(session_id):
            state = evaluate_queue_state(session_id, records=records)
        if state.get("queue_suspended"):
            return {
                "injected": False,
                "reason": state.get("block_reason") or "queue_suspended",
                "item": None,
                **state,
            }
        if not state["can_inject"]:
            eff_card_blocked = bool(
                state.get("effective_blocked_by_card", state["blocked_by_card"])
            )
            reason = (
                "blocked_by_card"
                if eff_card_blocked
                else "already_injected_for_turn"
                if (
                    state["stop_turn_id"] is not None
                    and not state["injecting"]
                    and (
                        _last_injected_turn.get(session_id) == state["stop_turn_id"]
                        or _read_queue_state(queue_dir(session_id)).get("last_injected_turn")
                        == state["stop_turn_id"]
                    )
                )
                else "not_stopped"
            )
            return {
                "injected": False,
                "reason": reason,
                "item": None,
                **state,
            }

        # 队首实质硬失败指数退避门控（PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1）：
        # 在退避窗口内直接跳过，避免 2 秒巡检高频轰炸故障终端；队首变更时清空旧退避账本。
        head_item_id = str(raw_items[0].get("id") or "")
        st_retry = _read_queue_state(queue_dir(session_id))
        recorded_retry_id = st_retry.get("retry_item_id")
        if recorded_retry_id and recorded_retry_id != head_item_id:
            _clear_retry_ledger_locked(st_retry)
            _write_queue_state(queue_dir(session_id), st_retry)
        elif recorded_retry_id == head_item_id:
            next_retry_after_ms = st_retry.get("next_retry_after_ms")
            now_check_ms = int(time.time() * 1000)
            if isinstance(next_retry_after_ms, (int, float)) and now_check_ms < int(next_retry_after_ms):
                return {
                    "injected": False,
                    "reason": "retry_backoff",
                    "item": None,
                    "next_retry_after_ms": int(next_retry_after_ms),
                    **state,
                }
        if not sync:
            busy_wait_s = _busy_retry_remaining_s(session_id, head_item_id)
            if busy_wait_s > 0.0:
                return {
                    "injected": False,
                    "reason": "busy_backoff",
                    "item": None,
                    "retry_after_s": round(busy_wait_s, 2),
                    **state,
                }

        acquired_guard = _acquire_inject_guard_token(session_id, cross_thread=not sync)
        if acquired_guard is None:
            return {
                "injected": False,
                "reason": "not_stopped",
                "item": None,
                **state,
                "session_stopped": False,
                "can_inject": False,
                "injecting": True,
            }
        inject_fd, guard_token = acquired_guard

        earliest, _rem_items, _pop_ctrl = _pop_earliest_impl(session_id, records=records)
        if earliest is None:
            _release_inject_guard_token(session_id, inject_fd, guard_token)
            return {"injected": False, "reason": "empty", "item": None}

        # job_id 只认结构化字段：条目从盘上读回来时那条一次性迁移已经补过了，投喂这一端
        # 不再反解提示词文本——格式一变（标签改名、属性顺序变化、单引号）就会静默失配，
        # 而失配的代价是幂等去重失效、同一条回传被灌进终端两次。
        job_id = earliest.get("job_id")

        # ── 幂等去重检查（[P0-1] & [P0-2]） ─────────────────────────────
        # 若该消息包含 job_id 且目标会话近期记录中已经包含该 job_id 的回传报文，
        # 判定为历史已送达：直接消费出队，绝不向终端二次灌入相同内容！
        already_present = False
        if job_id:
            from frago.session import record_reader

            with contextlib.suppress(Exception):
                recent_recs = record_reader.read_records(session_id, tail=True, limit=500)
                for r in recent_recs:
                    if getattr(r, "kind", "") != "user.say":
                        continue
                    t = (
                        (r.payload or {}).get("text", "")
                        if isinstance(r.payload, dict)
                        else str(r.payload or "")
                    )
                    if "<frago-async-callback" in t and (f'job_id="{job_id}"' in t or job_id in t):
                        already_present = True
                        break

        directory = queue_dir(session_id)
        persisted = _read_queue_state(directory)
        now_ms = int(time.time() * 1000)

        if already_present:
            # 命中幂等去重，持久化送达回执并推进派发单终态
            deliv_items = list(persisted.get("delivered_items") or [])
            deliv_items.append(earliest["id"])
            persisted["delivered_items"] = deliv_items[-100:]
            if job_id:
                deliv_jobs = list(persisted.get("delivered_job_ids") or [])
                deliv_jobs.append(job_id)
                persisted["delivered_job_ids"] = deliv_jobs[-100:]
            persisted.pop("inflight_item_id", None)
            persisted.pop("inflight_job_id", None)
            _write_queue_state(directory, persisted)
            _release_inject_guard_token(session_id, inject_fd, guard_token)
            if job_id:
                _sync_dispatch_job_delivered_and_finalize(job_id)
            return {
                "injected": True,
                "delivered": True,
                "deduped": True,
                "status": "delivered",
                "reason": "deduped_already_present",
                "item": _public_item(earliest),
                **state,
            }

        stop_turn_id = state["stop_turn_id"]
        if stop_turn_id:
            _last_injected_turn[session_id] = stop_turn_id
        _injecting_sessions.add(session_id)
        if stop_turn_id:
            persisted["last_injected_turn"] = stop_turn_id
        persisted["last_injected_at_ms"] = now_ms
        persisted["injecting_pid"] = os.getpid()
        persisted["injecting_started_at_ms"] = now_ms
        persisted["inflight_item_id"] = earliest["id"]
        persisted["inflight_job_id"] = job_id
        _write_queue_state(directory, persisted)

    if job_id:
        _sync_dispatch_job_delivering(job_id)

    send_ok = False
    send_error: Exception | None = None

    def _run_injection() -> None:
        nonlocal send_ok, send_error
        from frago.agent_driver.tmux_session import TmuxSendError
        from frago.server.services import session_send

        item_id = str(earliest.get("id") or "")
        hard_error_kind: str | None = None
        trip_block_reason: str | None = None

        try:
            try:
                res = _send_prompt(session_id, earliest["prompt"], earliest.get("cwd"))
                send_ok = bool(res is None or res)
                if not send_ok:
                    # 正常忙态 / 瞬时未就绪：绝不计入硬失败计数，不触发退避或熔断。
                    send_error = RuntimeError("终端瞬时忙碌或提交未被会话接收")
            except TmuxSendError as exc:
                err_kind = getattr(exc, "error_kind", "other")
                if err_kind == "busy":
                    send_ok = False
                    send_error = exc
                elif err_kind == "view_drifted":
                    # 方案 A（收窄修订版）：仅对 view_drifted（0 击键确定偏离）尝试最多 1 次受控重建
                    allow_rebuild = False
                    with _lock_for(session_id):
                        directory = queue_dir(session_id)
                        st = _read_queue_state(directory)
                        if st.get("retry_item_id") != item_id:
                            _clear_retry_ledger_locked(st)
                        rebuilds = int(st.get("auto_rebuild_attempts") or 0)
                        st["retry_item_id"] = item_id
                        st["last_failure_kind"] = "view_drifted"
                        st["last_failure_reason"] = str(exc)
                        if rebuilds < _MAX_VIEW_DRIFT_AUTO_REBUILDS:
                            allow_rebuild = True
                            st["auto_rebuild_attempts"] = rebuilds + 1
                        _write_queue_state(directory, st)

                    rebuilt_ok = False
                    rebuild_reason = "auto_rebuild_exhausted"
                    if allow_rebuild:
                        rebuilt_ok, rebuild_reason = session_send.try_rebuild_drifted_harness(
                            session_id,
                            cwd_hint=earliest.get("cwd"),
                        )
                    if rebuilt_ok:
                        try:
                            retry_res = _send_prompt(
                                session_id, earliest["prompt"], earliest.get("cwd")
                            )
                            send_ok = bool(retry_res is None or retry_res)
                            if not send_ok:
                                send_error = RuntimeError("切偏承载受控重建后仍未能确认送达")
                                hard_error_kind = "view_drifted"
                                trip_block_reason = "submit_view_drifted"
                        except Exception as retry_exc:  # noqa: BLE001
                            logger.warning(
                                "切偏承载重建后重发抛出异常（session=%s, item=%s）：%s",
                                session_id,
                                item_id,
                                retry_exc,
                                exc_info=True,
                            )
                            send_ok = False
                            send_error = retry_exc
                            hard_error_kind = "view_drifted"
                            trip_block_reason = "submit_view_drifted"
                    else:
                        send_ok = False
                        send_error = exc
                        hard_error_kind = "view_drifted"
                        trip_block_reason = "submit_view_drifted"
                        logger.warning(
                            "切偏承载跳过/耗尽受控重建，直接熔断队列（session=%s, item=%s, reason=%s）",
                            session_id,
                            item_id,
                            rebuild_reason,
                        )
                else:
                    # submit_unconfirmed / other：严禁自动重建，走指数退避 + 3 次熔断
                    send_ok = False
                    send_error = exc
                    hard_error_kind = (
                        err_kind if err_kind in ("submit_unconfirmed", "other") else "submit_unconfirmed"
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "自动注入队列消息时 _send_prompt 抛出未预期异常（session=%s, item=%s）：%s",
                    session_id,
                    item_id,
                    exc,
                    exc_info=True,
                )
                send_ok = False
                send_error = exc
                hard_error_kind = "submit_unconfirmed"

            if not send_ok:
                logger.warning(
                    "自动注入队列消息失败，归还队首（session=%s, item=%s, kind=%s）：%s",
                    session_id,
                    item_id,
                    hard_error_kind or "busy",
                    send_error,
                )
                with _lock_for(session_id):
                    if stop_turn_id and _last_injected_turn.get(session_id) == stop_turn_id:
                        _last_injected_turn.pop(session_id, None)
                    directory = queue_dir(session_id)
                    st = _read_queue_state(directory)
                    if stop_turn_id and st.get("last_injected_turn") == stop_turn_id:
                        st.pop("last_injected_turn", None)
                    st.pop("injecting_pid", None)
                    st.pop("injecting_started_at_ms", None)
                    st.pop("inflight_item_id", None)
                    st.pop("inflight_job_id", None)

                    if hard_error_kind == "view_drifted":
                        st["retry_item_id"] = item_id
                        st["consecutive_hard_failures"] = (
                            int(st.get("consecutive_hard_failures") or 0) + 1
                        )
                        st["last_failure_kind"] = "view_drifted"
                        st["last_failure_reason"] = str(send_error or "")
                        st.pop("next_retry_after_ms", None)
                        trip_block_reason = "submit_view_drifted"
                    elif hard_error_kind is not None:
                        if st.get("retry_item_id") != item_id:
                            _clear_retry_ledger_locked(st)
                        fails = int(st.get("consecutive_hard_failures") or 0) + 1
                        st["retry_item_id"] = item_id
                        st["consecutive_hard_failures"] = fails
                        st["last_failure_kind"] = hard_error_kind
                        st["last_failure_reason"] = str(send_error or "")
                        if fails >= _MAX_CONSECUTIVE_HARD_FAILURES:
                            st.pop("next_retry_after_ms", None)
                            trip_block_reason = "queue_retry_circuit_open"
                        else:
                            backoff_idx = min(
                                fails - 1, len(_HARD_FAILURE_BACKOFF_SCHEDULE_S) - 1
                            )
                            backoff_s = _HARD_FAILURE_BACKOFF_SCHEDULE_S[backoff_idx]
                            st["next_retry_after_ms"] = int(time.time() * 1000) + int(
                                backoff_s * 1000
                            )
                    else:
                        _record_busy_retry(session_id, item_id)
                    _write_queue_state(directory, st)
                    prepend_item(session_id, earliest)

                if trip_block_reason:
                    suspend_queue(session_id, block_reason=trip_block_reason)
                    logger.warning(
                        "队列触发故障熔断并挂起（session=%s, item=%s, block_reason=%s）",
                        session_id,
                        item_id,
                        trip_block_reason,
                    )
                if job_id:
                    _sync_dispatch_job_queued_on_failure(job_id, str(send_error or ""))
            else:
                with _lock_for(session_id):
                    directory = queue_dir(session_id)
                    st = _read_queue_state(directory)
                    deliv_items = list(st.get("delivered_items") or [])
                    deliv_items.append(earliest["id"])
                    st["delivered_items"] = deliv_items[-100:]
                    if job_id:
                        deliv_jobs = list(st.get("delivered_job_ids") or [])
                        deliv_jobs.append(job_id)
                        st["delivered_job_ids"] = deliv_jobs[-100:]
                    _clear_retry_ledger_locked(st)
                    _clear_busy_retry_state(session_id)
                    st.pop("inflight_item_id", None)
                    st.pop("inflight_job_id", None)
                    _write_queue_state(directory, st)
                if job_id:
                    _sync_dispatch_job_delivered_and_finalize(job_id)
        finally:
            try:
                with _lock_for(session_id):
                    _injecting_sessions.discard(session_id)
                    directory = queue_dir(session_id)
                    st = _read_queue_state(directory)
                    if st.get("injecting_pid") == os.getpid():
                        st.pop("injecting_pid", None)
                        st.pop("injecting_started_at_ms", None)
                        st.pop("inflight_item_id", None)
                        st.pop("inflight_job_id", None)
                        _write_queue_state(directory, st)
            finally:
                _release_inject_guard_token(session_id, inject_fd, guard_token)
            if not sync and send_ok and not get_queue_control_state(session_id).get("queue_suspended"):
                schedule_auto_inject_after_settle(session_id, delay_s=0.8)

    if sync:
        _run_injection()
        if not send_ok:
            return {
                "injected": False,
                "delivered": False,
                "status": "failed",
                "reason": "send_failed",
                "error": str(send_error) if send_error else "not_accepted",
                "item": None,
                **state,
            }
        return {
            "injected": True,
            "delivered": True,
            "status": "delivered",
            "reason": "ok",
            "item": _public_item(earliest),
            **state,
        }

    try:
        worker = threading.Thread(
            target=_run_injection,
            name=f"queue-inject-{session_id[:16]}",
            daemon=True,
        )
        worker.start()
    except Exception as start_exc:  # noqa: BLE001
        logger.warning(
            "启动队列自动注入后台线程失败，立即归还队首并释放注入锁（session=%s, item=%s）：%s",
            session_id,
            earliest.get("id"),
            start_exc,
            exc_info=True,
        )
        try:
            with _lock_for(session_id):
                _injecting_sessions.discard(session_id)
                if stop_turn_id and _last_injected_turn.get(session_id) == stop_turn_id:
                    _last_injected_turn.pop(session_id, None)
                directory = queue_dir(session_id)
                st = _read_queue_state(directory)
                if stop_turn_id and st.get("last_injected_turn") == stop_turn_id:
                    st.pop("last_injected_turn", None)
                if st.get("injecting_pid") == os.getpid():
                    st.pop("injecting_pid", None)
                    st.pop("injecting_started_at_ms", None)
                st.pop("inflight_item_id", None)
                st.pop("inflight_job_id", None)
                _write_queue_state(directory, st)
                prepend_item(session_id, earliest)
        finally:
            _release_inject_guard_token(session_id, inject_fd, guard_token)
        if job_id:
            _sync_dispatch_job_queued_on_failure(job_id, f"thread_start_failed: {start_exc}")
        return {
            "injected": False,
            "accepted": False,
            "delivering": False,
            "status": "failed",
            "reason": "thread_start_failed",
            "error": str(start_exc),
            "item": None,
            **state,
        }

    return {
        "injected": False,
        "accepted": True,
        "delivering": True,
        "status": "delivering",
        "reason": "delivering",
        "item": _public_item(earliest),
        **state,
    }


def schedule_auto_inject_after_settle(
    session_id: str,
    *,
    delay_s: float = 0.8,
    max_retries: int | None = None,
    retry_delay_s: float | None = None,
    turn_seq: int | None = None,
    expected_abort_epoch: int | None = None,
) -> None:
    """在轮次完成信号到达后静置并检查自动注入；若 Stop hook 仍在运行（``not_stopped``），
    按退避节拍持续重试直到会话真正停稳后自动注入，无需等待前端切回该会话。
    """
    if turn_seq is not None and int(turn_seq) < current_turn_seq(session_id):
        logger.info(
            "丢弃旧轮次的迟到静置调度（session=%s event_turn_seq=%s current=%s）",
            session_id,
            turn_seq,
            current_turn_seq(session_id),
        )
        return
    cur_epoch = current_abort_epoch(session_id)
    if expected_abort_epoch is not None and int(expected_abort_epoch) < cur_epoch:
        logger.info(
            "丢弃旧打断纪元的静置调度（session=%s expected_abort_epoch=%s current=%s）",
            session_id,
            expected_abort_epoch,
            cur_epoch,
        )
        return
    captured_seq = int(turn_seq) if turn_seq is not None else current_turn_seq(session_id)
    captured_epoch = int(expected_abort_epoch) if expected_abort_epoch is not None else cur_epoch
    try:
        raw_items = list_raw_queue(session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("静置自动注入调度读取队列失败（session=%s）：%s", session_id, exc)
        return
    if not raw_items:
        with _locks_guard:
            _queued_sessions.discard(session_id)
        _cancel_settle_timer(session_id)
        return

    with _locks_guard:
        _queued_sessions.add(session_id)
    if get_queue_control_state(session_id).get("queue_suspended"):
        _cancel_settle_timer(session_id)
        return
    _cancel_settle_timer(session_id)
    limit = len(SETTLE_RETRY_DELAYS) if max_retries is None else max(0, int(max_retries))

    def _schedule_step(wait_s: float, attempt: int) -> None:
        with _locks_guard:
            old = _settle_timers.get(session_id)
            timer = get_default_timer_scheduler().schedule(
                max(0.0, float(wait_s)),
                _run_step,
                args=(attempt,),
            )
            _settle_timers[session_id] = timer
        if old is not None and old is not timer:
            old.cancel()

    def _run_step(attempt: int) -> None:
        with _locks_guard:
            _settle_timers.pop(session_id, None)
        if captured_seq > 0 and captured_seq < current_turn_seq(session_id):
            return
        if captured_epoch < current_abort_epoch(session_id):
            return
        try:
            if get_queue_control_state(session_id).get("queue_suspended"):
                return
            remaining = list_raw_queue(session_id)
            if not remaining:
                with _locks_guard:
                    _queued_sessions.discard(session_id)
                return
            outcome = try_auto_inject(
                session_id,
                expected_turn_seq=captured_seq if captured_seq > 0 else None,
                expected_abort_epoch=captured_epoch if captured_epoch > 0 else None,
            )
            if outcome.get("injected"):
                return
            if outcome.get("reason") == "not_stopped" and attempt < limit:
                next_wait = (
                    float(retry_delay_s)
                    if retry_delay_s is not None
                    else SETTLE_RETRY_DELAYS[min(attempt, len(SETTLE_RETRY_DELAYS) - 1)]
                )
                _schedule_step(next_wait, attempt + 1)
        except Exception:  # noqa: BLE001
            logger.debug("延迟检查自动注入失败（session=%s）", session_id, exc_info=True)

    _schedule_step(delay_s, 0)


def scan_persisted_queued_sessions() -> set[str]:
    """扫描持久化存储中的所有非空队列会话，覆盖所有内核家族目录。"""
    found: set[str] = set()
    try:
        root = sessions_root()
        if root.is_dir():
            for qfile in root.glob(f"*/*/{QUEUE_FILENAME}"):
                sid = qfile.parent.name
                if not sid:
                    continue
                data = read_queue(qfile.parent)
                if data.get("items"):
                    found.add(sid)
    except Exception:  # noqa: BLE001
        logger.debug("扫描持久化非空队列失败", exc_info=True)
    return found


def _seed_queued_sessions_once() -> None:
    """进程首次巡检时初始化活跃队列集合。"""
    global _seeded_from_disk
    with _locks_guard:
        if _seeded_from_disk:
            return
        _seeded_from_disk = True

    root = _sessions_root()
    index_file = root / ACTIVE_QUEUES_FILENAME
    indexed, is_seeded = _read_active_queues_index_with_meta()
    if index_file.is_file() and is_seeded:
        with _locks_guard:
            _queued_sessions.update(indexed)
        return

    # 首次初始化或存量索引未标记 seeded 时，执行唯一一次存量扫描建索引
    found = scan_persisted_queued_sessions()
    with _active_queues_file_lock():
        current, _ = _read_active_queues_index_with_meta()
        merged = current | found
        _write_active_queues_index(merged, seeded=True)
    with _locks_guard:
        _queued_sessions.update(merged)


def patrol_active_queues(*, sync: bool = False) -> list[str]:
    """巡检所有当前存在待发消息的会话，一旦某场会话已处于 stop 且无未作答交互卡，自动触发队首注入。

    这一步兜住三类不走 ``SessionStream._on_turn_complete`` 的后台场景：
    1. 会话自始至终未在前端点开过 ``/records``（或服务重启后尚未点开）；
    2. ``codex`` / ``agy`` 等不经由 ``SessionStream`` 监听的家族；
    3. Stop hook 耗时极长、超出单次退避窗口后才结束的会话。
    """
    _seed_queued_sessions_once()
    # 彻底移除 scan_persisted_queued_sessions() 全盘 glob 扫描上万个历史目录！
    # 直接读取轻量索引文件（几百字节），支持跨进程写入（CLI/watcher 入队）同步
    with contextlib.suppress(Exception):
        active_from_disk = _read_active_queues_index()
        with _locks_guard:
            _queued_sessions.update(active_from_disk)

    with _locks_guard:
        candidates = list(_queued_sessions)
    injected_sids: list[str] = []
    for sid in candidates:
        try:
            raw_items = list_raw_queue(sid)
            if any(
                it.get("job_id")
                or (isinstance(it.get("prompt"), str) and "<frago-async-callback" in it["prompt"])
                for it in raw_items
            ):
                with contextlib.suppress(Exception):
                    from frago.session.async_dispatch import strip_callback_inbox_owned_queue_items

                    if strip_callback_inbox_owned_queue_items(sid):
                        raw_items = list_raw_queue(sid)
            directory = queue_dir(sid)
            st = _read_queue_state(directory)
            inflight_id = st.get("inflight_item_id")
            if not raw_items and not inflight_id:
                unregister_active_queue_session(sid)
                continue
            outcome = try_auto_inject(sid, sync=sync)
            if outcome.get("injected"):
                injected_sids.append(sid)
        except Exception:  # noqa: BLE001
            logger.debug("后台巡检队列自动注入失败（session=%s）", sid, exc_info=True)
    return injected_sids


_patrolling = False
_patrol_executor: ThreadPoolExecutor | None = None


def shutdown_patrol_executor(*, wait: bool = False) -> None:
    """Shut down the bounded single-worker patrol executor (invoked on server teardown)."""
    global _patrol_executor
    with _locks_guard:
        executor = _patrol_executor
        _patrol_executor = None
    if executor is not None:
        with contextlib.suppress(Exception):
            executor.shutdown(wait=wait, cancel_futures=True)


def patrol_active_queues_async() -> None:
    """在共享单线程有界执行器中触发一次队列巡检，避免每次新启短命守护线程。"""
    global _patrolling, _patrol_executor
    _seed_queued_sessions_once()
    with _locks_guard:
        if not _queued_sessions or _patrolling:
            return
        _patrolling = True
        if _patrol_executor is None:
            _patrol_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="frago-queue-patrol",
            )
        executor = _patrol_executor

    def _worker() -> None:
        global _patrolling
        try:
            patrol_active_queues(sync=False)
        finally:
            with _locks_guard:
                _patrolling = False

    try:
        executor.submit(_worker)
    except RuntimeError:
        with _locks_guard:
            _patrolling = False


