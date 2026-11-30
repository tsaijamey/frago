"""统一线程安全会话记录热缓存（LRU + TTL + 指纹校验）。

五家引擎（Claude Code / CoreAgent / agy / codex / opencode）的记录翻译层共用这一套
进程内缓存治理，避免前端分页、增量轮询或补页时反复整场重读盘 / 查 SQLite 并全量翻译。

分层：核心数据层，NEVER import ``server/`` 或 ``cli/``。
"""

from __future__ import annotations

import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from threading import Lock
from typing import Any

__all__ = [
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_TTL_SECONDS",
    "RecordListCache",
    "clear_all_record_caches",
    "evict_all_expired",
]

DEFAULT_MAX_ENTRIES = 32
DEFAULT_TTL_SECONDS = 1800.0


@dataclass
class _CacheEntry[T]:
    fingerprint: Any
    records: list[T]
    last_access: float


_REGISTRY_LOCK = Lock()
_REGISTERED_CACHES: list[weakref.ref[RecordListCache[Any]]] = []


def _register_cache(cache: RecordListCache[Any]) -> None:
    with _REGISTRY_LOCK:
        _REGISTERED_CACHES[:] = [ref for ref in _REGISTERED_CACHES if ref() is not None]
        _REGISTERED_CACHES.append(weakref.ref(cache))


def _live_caches() -> list[RecordListCache[Any]]:
    with _REGISTRY_LOCK:
        alive: list[RecordListCache[Any]] = []
        kept_refs: list[weakref.ref[RecordListCache[Any]]] = []
        for ref in _REGISTERED_CACHES:
            inst = ref()
            if inst is not None:
                alive.append(inst)
                kept_refs.append(ref)
        _REGISTERED_CACHES[:] = kept_refs
        return alive


class RecordListCache[T]:
    """线程安全、带指纹校验与 TTL 的有界 LRU 记录列表缓存。

    - ``fingerprint is None`` 时一律视为不可缓存（``get`` 返回 ``None``、``put`` 忽略），
      确保单测打桩底层数据源且无真实落盘载体时不串味。
    - 读取命中时刷新 ``last_access`` 并移到 LRU 队尾；超期条目视为未命中并立即淘汰。
    - 缓存返回的列表由调用方只读切片，NEVER 原地修改。
    """

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        *,
        name: str = "",
        register: bool = True,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(0, int(max_entries))
        self._ttl_seconds = float(ttl_seconds)
        self._name = name
        self._clock = clock
        self._entries: OrderedDict[Hashable, _CacheEntry[T]] = OrderedDict()
        self._lock = Lock()
        self._hits = 0
        self._misses = 0
        if register:
            _register_cache(self)

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _is_expired(self, entry: _CacheEntry[T], now: float) -> bool:
        if self._ttl_seconds <= 0:
            return True
        return (now - entry.last_access) >= self._ttl_seconds

    def get(self, key: Hashable, fingerprint: Any) -> list[T] | None:
        """按 ``(key, fingerprint)`` 取缓存；未命中、超期或指纹不匹配返回 ``None``。"""
        if fingerprint is None:
            with self._lock:
                self._misses += 1
            return None

        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            now = self._now()
            if self._is_expired(entry, now):
                del self._entries[key]
                self._misses += 1
                return None
            if entry.fingerprint != fingerprint:
                del self._entries[key]
                self._misses += 1
                return None
            entry.last_access = now
            self._entries.move_to_end(key)
            self._hits += 1
            return entry.records

    def put(self, key: Hashable, fingerprint: Any, records: list[T]) -> None:
        """写入缓存并按 LRU 淘汰超出 ``max_entries`` 的最旧条目。"""
        if fingerprint is None or self._max_entries <= 0:
            return

        with self._lock:
            now = self._now()
            self._entries[key] = _CacheEntry(
                fingerprint=fingerprint,
                records=records,
                last_access=now,
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def evict_expired(self) -> int:
        """清理全部已超期条目，返回清理条数。"""
        with self._lock:
            now = self._now()
            expired_keys = [
                key for key, entry in self._entries.items() if self._is_expired(entry, now)
            ]
            for key in expired_keys:
                del self._entries[key]
            return len(expired_keys)

    def clear(self) -> None:
        """清空全部缓存条目并重置命中统计。"""
        with self._lock:
            self._entries.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> dict[str, int]:
        """返回当前条目数与命中/未命中统计。"""
        with self._lock:
            return {
                "entries": len(self._entries),
                "hits": self._hits,
                "misses": self._misses,
                "max_entries": self._max_entries,
            }

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def clear_all_record_caches() -> None:
    """清空所有已注册的 :class:`RecordListCache` 实例。"""
    for cache in _live_caches():
        cache.clear()


def evict_all_expired() -> int:
    """巡检所有已注册的 :class:`RecordListCache` 实例并清理超期条目，返回总清理条数。"""
    total = 0
    for cache in _live_caches():
        total += cache.evict_expired()
    return total
