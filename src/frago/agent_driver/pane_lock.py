"""全链路统一的物理 tmux 窗格跨进程 + 线程内重入写锁原语。

按 ``tmux_name`` / 规范 ``session_id`` 归一化为同一把物理窗格写锁，覆盖：
- ``TmuxAgentSession`` 投喂临界区（PA 与 WebUI 双 ``WarmSessionPool`` 共享同一窗格锁）
- ``session_send``（``send`` / ``send_queued`` / ``send_when_idle`` / 软中断）
- ``stage_orchestrator`` 投喂
- ``team_sync_service`` 结对投喂
- ``pa_tmux_runner`` / ``ui_session_runner``
- ``cli/drive_command``

跨进程互斥支持三档：
1. POSIX：``fcntl.flock(LOCK_EX | LOCK_NB)``；
2. Windows：``msvcrt.locking(LK_NBLCK)``；
3. 兜底（无 ``fcntl`` 与 ``msvcrt``）：``O_CREAT | O_EXCL`` 原子锁文件（带死 PID 回收）。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

DEFAULT_PANE_LOCK_TIMEOUT_S: float = 30.0
_ATOMIC_STALE_TTL_S: float = 300.0

fcntl: Any = None
msvcrt: Any = None
if os.name == "nt":  # pragma: no cover - Windows runtime
    with contextlib.suppress(ImportError):
        import msvcrt as _msvcrt

        msvcrt = _msvcrt
else:
    try:
        import fcntl as _fcntl

        fcntl = _fcntl
    except ImportError:  # pragma: no cover - non-POSIX fallback
        with contextlib.suppress(ImportError):
            import msvcrt as _msvcrt

            msvcrt = _msvcrt


class PaneLockTimeoutError(TimeoutError):
    """在超时时间内未能获取物理窗格写锁。"""

    def __init__(self, key: str, timeout_s: float) -> None:
        self.lock_key = key
        self.timeout_s = timeout_s
        super().__init__(
            f"等待物理窗格写锁超时（pane={key!r}, timeout={timeout_s:.2f}s）"
        )


_REGISTRY_LOCK = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_STATE = threading.local()


def _get_thread_lock(abs_key: str) -> threading.RLock:
    with _REGISTRY_LOCK:
        lock = _THREAD_LOCKS.get(abs_key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[abs_key] = lock
        return lock


def _held_depths() -> dict[str, int]:
    depths = getattr(_THREAD_STATE, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_STATE.depths = depths
    return depths


def _sanitize_key(raw: str) -> str:
    safe = "".join(c if (c.isalnum() or c in "_-") else "_" for c in raw.strip())
    if not safe:
        return "default"
    if len(safe) > 120:
        digest = hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        return f"{safe[:80]}-{digest}"
    return safe


def normalize_pane_lock_key(
    *,
    tmux_name: str | None = None,
    session_id: str | None = None,
) -> str:
    """将 ``tmux_name`` 或 ``session_id`` 归一化为同一物理窗格锁键。

    ``session_id="abc"`` 与 ``tmux_name="frago-agent-abc"`` 归一化后完全一致。
    """
    if tmux_name and tmux_name.strip():
        return _sanitize_key(tmux_name)
    if session_id and session_id.strip():
        safe = "".join(
            c if (c.isalnum() or c in "_-") else "_" for c in session_id.strip()
        )
        return _sanitize_key(f"frago-agent-{safe}")
    return "default"


def _pane_lock_dir() -> Path:
    frago_home = os.environ.get("FRAGO_HOME", "").strip()
    base = Path(frago_home) if frago_home else (Path.home() / ".frago")
    return base / "locks" / "panes"


def pane_lock_path(
    *,
    tmux_name: str | None = None,
    session_id: str | None = None,
) -> Path:
    """返回指定物理窗格对应的跨进程锁文件路径。"""
    key = normalize_pane_lock_key(tmux_name=tmux_name, session_id=session_id)
    return _pane_lock_dir() / f"{key}.lock"


def _pid_alive(pid: int) -> bool:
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


def _try_os_lock(fd: int) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (BlockingIOError, OSError):
            return False
    if msvcrt is not None:  # pragma: no cover - Windows runtime
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            # 确保至少 1 字节存在以便 msvcrt 字节范围锁稳定生效
            if os.fstat(fd).st_size == 0:
                os.write(fd, b" ")
                os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    return False


def _release_os_lock(fd: int) -> None:
    if fcntl is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if msvcrt is not None:  # pragma: no cover - Windows runtime
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _try_acquire_atomic_lockfile(lock_file: Path) -> bool:
    """当 ``fcntl`` 与 ``msvcrt`` 均不可用时，使用 ``O_CREAT | O_EXCL`` 原子锁文件。"""
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        # 检查是否残留死进程或超时陈旧锁文件
        with contextlib.suppress(OSError):
            st = lock_file.stat()
            age = time.time() - st.st_mtime
            stale = age > _ATOMIC_STALE_TTL_S
            if not stale:
                raw = lock_file.read_text(encoding="utf-8", errors="ignore").strip()
                if raw.isdigit() and not _pid_alive(int(raw)):
                    stale = True
            if stale:
                lock_file.unlink(missing_ok=True)
        return False
    try:
        os.write(fd, f"{os.getpid()}\n".encode())
    finally:
        os.close(fd)
    return True


@contextlib.contextmanager
def pane_write_lock(
    *,
    tmux_name: str | None = None,
    session_id: str | None = None,
    timeout_s: float = DEFAULT_PANE_LOCK_TIMEOUT_S,
) -> Iterator[Path]:
    """获取按物理窗格归一化的跨进程 + 线程内重入写锁。

    锁只应包住投喂/按键/清空等短临界区，NEVER 包住整轮长时间完成等待。
    """
    key = normalize_pane_lock_key(tmux_name=tmux_name, session_id=session_id)
    lock_file = _pane_lock_dir() / f"{key}.lock"
    abs_key = os.path.abspath(str(lock_file))
    thread_lock = _get_thread_lock(abs_key)
    depths = _held_depths()

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    # 先获取进程内线程锁（支持超时，避免阻塞挂死）
    acquired_thread = False
    remaining = max(0.0, deadline - time.monotonic())
    if thread_lock.acquire(timeout=remaining):
        acquired_thread = True
    if not acquired_thread:
        raise PaneLockTimeoutError(key, timeout_s)

    try:
        depth = depths.get(abs_key, 0)
        if depth > 0:
            depths[abs_key] = depth + 1
            try:
                yield lock_file
            finally:
                depths[abs_key] = depth
            return

        lock_file.parent.mkdir(parents=True, exist_ok=True)

        use_fd_lock = (fcntl is not None) or (msvcrt is not None)
        if use_fd_lock:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                delay = 0.01
                acquired_os = False
                while True:
                    if _try_os_lock(fd):
                        acquired_os = True
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    time.sleep(min(delay, rem))
                    delay = min(delay * 1.5, 0.1)
                if not acquired_os:
                    raise PaneLockTimeoutError(key, timeout_s)

                depths[abs_key] = 1
                try:
                    yield lock_file
                finally:
                    depths.pop(abs_key, None)
                    _release_os_lock(fd)
            finally:
                os.close(fd)
        else:
            atomic_path = lock_file.with_suffix(".atomic.lock")
            delay = 0.01
            acquired_atomic = False
            while True:
                if _try_acquire_atomic_lockfile(atomic_path):
                    acquired_atomic = True
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                time.sleep(min(delay, rem))
                delay = min(delay * 1.5, 0.1)
            if not acquired_atomic:
                raise PaneLockTimeoutError(key, timeout_s)

            depths[abs_key] = 1
            try:
                yield atomic_path
            finally:
                depths.pop(abs_key, None)
                with contextlib.suppress(OSError):
                    atomic_path.unlink(missing_ok=True)
    finally:
        thread_lock.release()


__all__ = [
    "DEFAULT_PANE_LOCK_TIMEOUT_S",
    "PaneLockTimeoutError",
    "normalize_pane_lock_key",
    "pane_lock_path",
    "pane_write_lock",
]
