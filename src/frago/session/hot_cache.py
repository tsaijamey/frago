"""进程内热数据缓存的统一生命周期注册表。

服务端会话相关的热数据缓存（会话索引对象缓存、会话文件清单缓存等）分散在各自模块内，
由本模块提供统一的线程安全注册表：

- 各模块启动时通过 :func:`register_hot_cache` 注册自己的过期清理回调与统计回调；
- 后台周期巡检通过 :func:`evict_all_expired` 统一触发所有已注册缓存的 TTL 过期回收，
  单个缓存回调失败自动隔离，不影响其余缓存；
- 诊断/可观测接口通过 :func:`hot_cache_stats` 汇总各缓存的当前条目数、命中与淘汰计数。

分层：核心数据层，NEVER import ``server/`` 或 ``cli/``。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

__all__ = [
    "HotCacheRegistry",
    "evict_all_expired",
    "get_registry",
    "hot_cache_stats",
    "register_hot_cache",
    "unregister_hot_cache",
]

EvictFn = Callable[[], int]
StatsFn = Callable[[], dict[str, int]]


@dataclass(frozen=True)
class _CacheRegistration:
    name: str
    evict_fn: EvictFn
    stats_fn: StatsFn | None = None


class HotCacheRegistry:
    """线程安全的热缓存生命周期注册表（默认通过单例使用，也可独立实例化用于测试）。"""

    _instance: HotCacheRegistry | None = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _CacheRegistration] = {}

    @classmethod
    def get_instance(cls) -> HotCacheRegistry:
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def register(
        self,
        name: str,
        evict_fn: EvictFn,
        stats_fn: StatsFn | None = None,
    ) -> None:
        """注册或覆盖一个具名热缓存的过期清理与统计回调。"""
        cache_name = str(name).strip()
        if not cache_name:
            raise ValueError("hot cache name must not be empty")
        with self._lock:
            self._entries[cache_name] = _CacheRegistration(
                name=cache_name,
                evict_fn=evict_fn,
                stats_fn=stats_fn,
            )

    def unregister(self, name: str) -> bool:
        """注销指定名称的热缓存，返回是否确实移除了条目。"""
        with self._lock:
            return self._entries.pop(name, None) is not None

    def registered_names(self) -> list[str]:
        """返回当前所有已注册热缓存的名称列表（按注册顺序）。"""
        with self._lock:
            return list(self._entries.keys())

    def evict_all_expired(self) -> dict[str, int]:
        """遍历所有已注册热缓存执行过期清理并返回各自清理条数。

        单个缓存的清理回调若抛出异常会被捕获并记录告警，清理条数记为 0，绝不影响其余缓存。
        """
        with self._lock:
            registrations = list(self._entries.values())

        results: dict[str, int] = {}
        for reg in registrations:
            try:
                raw_count = reg.evict_fn()
                results[reg.name] = max(0, int(raw_count))
            except Exception as exc:  # noqa: BLE001 — 单个缓存异常隔离
                logger.warning("Hot cache eviction failed for '%s': %s", reg.name, exc)
                results[reg.name] = 0
        return results

    def stats(self) -> dict[str, dict[str, int]]:
        """汇总所有已注册热缓存的可观测统计信息（条目数、命中/未命中/淘汰数等）。"""
        with self._lock:
            registrations = list(self._entries.values())

        snapshot: dict[str, dict[str, int]] = {}
        for reg in registrations:
            if reg.stats_fn is None:
                snapshot[reg.name] = {}
                continue
            try:
                raw_stats = reg.stats_fn()
                if isinstance(raw_stats, dict):
                    snapshot[reg.name] = {
                        str(k): int(v)
                        for k, v in raw_stats.items()
                        if isinstance(v, (int, float)) and not isinstance(v, bool)
                    }
                else:
                    snapshot[reg.name] = {}
            except Exception as exc:  # noqa: BLE001 — 单个缓存统计异常隔离
                logger.warning("Hot cache stats failed for '%s': %s", reg.name, exc)
                snapshot[reg.name] = {}
        return snapshot


def get_registry() -> HotCacheRegistry:
    """获取进程内全局唯一的 :class:`HotCacheRegistry` 单例。"""
    return HotCacheRegistry.get_instance()


def register_hot_cache(
    name: str,
    evict_fn: EvictFn,
    stats_fn: StatsFn | None = None,
) -> None:
    """向全局注册表注册一个热缓存。"""
    get_registry().register(name, evict_fn, stats_fn)


def unregister_hot_cache(name: str) -> bool:
    """从全局注册表注销一个热缓存。"""
    return get_registry().unregister(name)


def evict_all_expired() -> dict[str, int]:
    """触发全局注册表中所有热缓存的过期清理。"""
    return get_registry().evict_all_expired()


def hot_cache_stats() -> dict[str, dict[str, int]]:
    """返回全局注册表中所有热缓存的当前统计快照。"""
    return get_registry().stats()
