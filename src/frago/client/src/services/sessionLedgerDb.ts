/**
 * SessionLedgerPersistence — Phase 3 / Gate 4C 受控浏览器持久化账本（frago_session_ledger_v1）。
 *
 * 严格落实 PM-RELEASE-20261216-SESSION-LEDGER-3 持久化防线：
 * 1. `scope_key` 实例/源作用域隔离，不同端口或实例绝不串用缓存；
 * 2. 四道 GC 硬闸统一经前端本体纯函数 `evictLedgerGc` 裁决：
 *    - 跨午夜清仓（`pinned_active` 保活豁免：运行中 / 待拍板 / 有队列回执 / 有草稿或在途意图 / 当前激活）；
 *    - 200 会话头 / 40 尾部窗口 / 30 MB 总量硬上限（配额紧张时自动收紧至 10 尾部）；
 * 3. `32 KB` 裁剪禁区护栏（`sanitizeRecordForCache`）：仅裁工具原始输出，严禁裁人机正文与拍板卡；
 * 4. 任何 IndexedDB 不可用、隐私模式拒绝或配额异常均静默降级 `degraded_memory_only`，零阻断、零报错弹窗。
 */

import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import {
  LEDGER_MAX_BYTES,
  LEDGER_MAX_RECORD_TAILS,
  LEDGER_MAX_SESSIONS,
  LEDGER_MAX_TAIL_RECORDS,
  countInFlightDispatches,
  emptySessionDispatchesProjection,
  evictLedgerGc,
  filterRecordsForSession,
  isIntentActive,
  sanitizeRecordForCache,
  type LedgerGcCandidate,
} from '@/ontology/runtime';
import {
  getEffectiveLedgerQueueCount,
  localDayKey,
  useSessionLedgerStore,
  type SessionLedgerEntry,
} from '@/stores/sessionLedgerStore';

export const LEDGER_DB_NAME = 'frago_session_ledger_v1';
export const LEDGER_DB_VERSION = 1;
const STORE_META = 'meta';
const STORE_SESSIONS = 'sessions';
const STORE_RECORD_TAILS = 'record_tails';
const FLUSH_DEBOUNCE_MS = 500;
const FULL_GC_INTERVAL_MS = 60_000;
const DIRTY_GC_THRESHOLD = 32;

async function withCrossTabLedgerLock<T>(scopeKey: string, fn: () => Promise<T>): Promise<T> {
  const locks =
    typeof navigator !== 'undefined'
      ? (navigator as Navigator & {
          locks?: { request?: <R>(name: string, cb: () => Promise<R>) => Promise<R> };
        }).locks
      : undefined;
  if (locks && typeof locks.request === 'function') {
    try {
      return await locks.request(`frago_ledger_db:${scopeKey}`, fn);
    } catch {
      // 某些受限上下文下 navigator.locks 可能抛 SecurityError，静默降级直执行
    }
  }
  return fn();
}

export interface PersistedMetaRow {
  scope_key: string;
  server_boot_id: string | null;
  last_gc_day_key: string;
  updated_at: number;
}

export interface PersistedSessionHeadRow {
  scoped_key: string;
  scope_key: string;
  session_id: string;
  dayKey: string;
  viewedDayKey: string | null;
  lastViewedAt: number;
  watermark: SessionLedgerEntry['watermark'];
  runtime: SessionLedgerEntry['runtime'];
  queue: SessionLedgerEntry['queue'];
  inbox: SessionLedgerEntry['inbox'];
  dispatches?: SessionLedgerEntry['dispatches'];
  optimistic: SessionLedgerEntry['optimistic'];
  lastObservedUserSeq: number;
  hasDraft: boolean;
}

export interface PersistedRecordTailRow {
  scoped_key: string;
  scope_key: string;
  session_id: string;
  hasOlder: boolean;
  items: WorkbenchRecord[];
  tailBytes: number;
  updatedAt: number;
}

export function resolveLedgerScopeKey(): string {
  if (typeof window !== 'undefined' && window.location?.origin) {
    return `origin:${window.location.origin}`;
  }
  return 'origin:local';
}

function scopedKey(scopeKey: string, sessionId: string): string {
  return `${scopeKey}::${sessionId}`;
}

function estimateUtf8Bytes(value: unknown): number {
  try {
    const json = JSON.stringify(value);
    if (typeof TextEncoder !== 'undefined') {
      return new TextEncoder().encode(json).byteLength;
    }
    return json.length * 2;
  } catch {
    return 0;
  }
}

/**
 * 纯函数：把内存账本条目规范化为受控持久化行（过滤异会话记录、截取尾部 120 条、32KB 工具输出裁剪、执行四道 GC）。
 */
export function buildControlledPersistenceSnapshot(
  entries: readonly SessionLedgerEntry[],
  options: {
    scopeKey: string;
    activeSessionId: string | null;
    todayKey?: string;
    quotaPressureHigh?: boolean;
    nowMs?: number;
    /** DB 中既有存量尾部字节表（覆盖被内存 20 窗口淘汰但仍留在 IndexedDB 的会话，确保 40 尾部/30MB 硬闸生效）。 */
    existingPersistedTailBytesBySession?: ReadonlyMap<string, number>;
    /**
     * 仅本页签显式 markSessionMissing 产生的删除墓碑集合。
     * 严禁再把「DB 中存在但不在当前页签内存」的他页签会话全部删除（防止多页签互删共享 DB）。
     */
    tombstonedSessionIds?: ReadonlySet<string>;
    /** 可选：DB 中既有的持久化会话头（用于跨日 GC 清理其他已过期的旧会话，同时严格保活他页签今日会话）。 */
    existingPersistedHeads?: readonly PersistedSessionHeadRow[];
    /** 可选：仅序列化指定脏会话集合，避免每次刷盘全量重刷未变更会话。 */
    dirtySessionIds?: ReadonlySet<string>;
  }
): {
  heads: PersistedSessionHeadRow[];
  tails: PersistedRecordTailRow[];
  deleteSessionIds: string[];
  evictTailSessionIds: string[];
} {
  const todayKey = options.todayKey ?? localDayKey(options.nowMs ?? Date.now());
  const nowMs = options.nowMs ?? Date.now();
  const existingTailBytes = options.existingPersistedTailBytesBySession;
  const dirtyFilter = options.dirtySessionIds;
  const sanitizedTailMap = new Map<
    string,
    { items: WorkbenchRecord[]; hasOlder: boolean; tailBytes: number }
  >();
  const candidates: LedgerGcCandidate[] = [];
  const liveSessionIdSet = new Set<string>();

  for (const entry of entries) {
    if (!entry.sessionId) continue;
    liveSessionIdSet.add(entry.sessionId);
    const isDirty = !dirtyFilter || dirtyFilter.has(entry.sessionId);
    const persistedBytes = existingTailBytes?.get(entry.sessionId) ?? 0;

    let effectiveTailBytes = persistedBytes;
    let hasRecordTail = persistedBytes > 0;
    if (isDirty) {
      const scopedRecords = filterRecordsForSession(entry.records.items, entry.sessionId);
      const tailSlice =
        scopedRecords.length > LEDGER_MAX_TAIL_RECORDS
          ? scopedRecords.slice(-LEDGER_MAX_TAIL_RECORDS)
          : scopedRecords;
      const sanitizedItems = tailSlice.map((r) => sanitizeRecordForCache(r));
      const memTailBytes = sanitizedItems.length > 0 ? estimateUtf8Bytes(sanitizedItems) : 0;
      effectiveTailBytes = sanitizedItems.length > 0 ? memTailBytes : persistedBytes;
      hasRecordTail = sanitizedItems.length > 0 || persistedBytes > 0;

      if (sanitizedItems.length > 0) {
        sanitizedTailMap.set(entry.sessionId, {
          items: sanitizedItems,
          hasOlder: entry.records.hasOlder || scopedRecords.length > tailSlice.length,
          tailBytes: memTailBytes,
        });
      }
    } else if (entry.records.items.length > 0) {
      hasRecordTail = true;
    }

    candidates.push({
      sessionId: entry.sessionId,
      dayKey: entry.dayKey,
      viewedDayKey: entry.viewedDayKey,
      lastViewedAt: entry.lastViewedAt,
      running: Boolean(entry.runtime.running),
      hasRunningWorker: Boolean(
        entry.runtime.hasRunningWorker || countInFlightDispatches(entry.dispatches) > 0
      ),
      needDecision: Boolean(entry.runtime.needDecision),
      queueCount: getEffectiveLedgerQueueCount(entry),
      inboxCount: Math.max(
        entry.inbox.count,
        entry.dispatches.awaiting_delivery_count ?? 0,
        entry.runtime.callbackQueued ? 1 : 0
      ),
      hasDraftOrOptimistic: Boolean(entry.hasDraft || entry.optimistic.some(isIntentActive)),
      isActiveSession: entry.sessionId === options.activeSessionId,
      hasRecordTail,
      tailBytes: effectiveTailBytes,
    });
  }

  // 将 DB 中存在但不在当前页签内存的会话头纳入统一 GC 评估：
  // 他页签刚刚打开的今日会话（dayKey >= todayKey 或 viewedDayKey >= todayKey）或活跃态受 GC 保活保护，绝不误删；
  // 只有真正跨日过期（evictable）或超配额的非保活会话才会被清理。
  if (options.existingPersistedHeads) {
    for (const head of options.existingPersistedHeads) {
      if (!head.session_id || liveSessionIdSet.has(head.session_id)) continue;
      if (options.tombstonedSessionIds?.has(head.session_id)) continue;
      const persistedBytes = existingTailBytes?.get(head.session_id) ?? 0;
      const queueCount = head.queue?.loaded
        ? head.queue.items.length
        : Math.max(head.queue?.items?.length ?? 0, head.runtime?.queueCountHint ?? 0);
      candidates.push({
        sessionId: head.session_id,
        dayKey: head.dayKey,
        viewedDayKey: head.viewedDayKey,
        lastViewedAt: head.lastViewedAt,
        running: Boolean(head.runtime?.running),
        hasRunningWorker: Boolean(
          head.runtime?.hasRunningWorker || countInFlightDispatches(head.dispatches) > 0
        ),
        needDecision: Boolean(head.runtime?.needDecision),
        queueCount,
        inboxCount: Math.max(
          head.inbox?.count ?? 0,
          head.dispatches?.awaiting_delivery_count ?? 0,
          head.runtime?.callbackQueued ? 1 : 0
        ),
        hasDraftOrOptimistic: Boolean(
          head.hasDraft || (Array.isArray(head.optimistic) && head.optimistic.some(isIntentActive))
        ),
        isActiveSession: false,
        hasRecordTail: persistedBytes > 0,
        tailBytes: persistedBytes,
      });
    }
  }

  const gcPlan = evictLedgerGc(candidates, {
    todayKey,
    maxSessions: LEDGER_MAX_SESSIONS,
    maxRecordTails: options.quotaPressureHigh ? 10 : LEDGER_MAX_RECORD_TAILS,
    maxTailBytes: LEDGER_MAX_BYTES,
    quotaPressureHigh: options.quotaPressureHigh,
  });

  const deleteSet = new Set(gcPlan.deleteSessionIds);
  if (options.tombstonedSessionIds) {
    for (const tombSid of options.tombstonedSessionIds) {
      if (tombSid && !liveSessionIdSet.has(tombSid)) {
        deleteSet.add(tombSid);
      }
    }
  }
  const evictTailSet = new Set(gcPlan.evictTailSessionIds);
  const heads: PersistedSessionHeadRow[] = [];
  const tails: PersistedRecordTailRow[] = [];

  for (const entry of entries) {
    if (!entry.sessionId || deleteSet.has(entry.sessionId)) continue;
    if (dirtyFilter && !dirtyFilter.has(entry.sessionId)) continue;
    const sk = scopedKey(options.scopeKey, entry.sessionId);
    heads.push({
      scoped_key: sk,
      scope_key: options.scopeKey,
      session_id: entry.sessionId,
      dayKey: entry.dayKey,
      viewedDayKey: entry.viewedDayKey,
      lastViewedAt: entry.lastViewedAt,
      watermark: entry.watermark,
      runtime: entry.runtime,
      queue: entry.queue,
      inbox: entry.inbox,
      dispatches: entry.dispatches,
      optimistic: entry.optimistic.filter((it) => isIntentActive(it)),
      lastObservedUserSeq: entry.lastObservedUserSeq,
      hasDraft: entry.hasDraft,
    });

    const tail = sanitizedTailMap.get(entry.sessionId);
    if (tail && !evictTailSet.has(entry.sessionId)) {
      tails.push({
        scoped_key: sk,
        scope_key: options.scopeKey,
        session_id: entry.sessionId,
        hasOlder: tail.hasOlder,
        items: tail.items,
        tailBytes: tail.tailBytes,
        updatedAt: nowMs,
      });
    }
  }

  return {
    heads,
    tails,
    deleteSessionIds: [...deleteSet],
    evictTailSessionIds: gcPlan.evictTailSessionIds,
  };
}

function openLedgerDatabase(idbFactory: IDBFactory): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    try {
      const req = idbFactory.open(LEDGER_DB_NAME, LEDGER_DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_META)) {
          db.createObjectStore(STORE_META, { keyPath: 'scope_key' });
        }
        if (!db.objectStoreNames.contains(STORE_SESSIONS)) {
          const store = db.createObjectStore(STORE_SESSIONS, { keyPath: 'scoped_key' });
          store.createIndex('by_scope', 'scope_key', { unique: false });
        }
        if (!db.objectStoreNames.contains(STORE_RECORD_TAILS)) {
          const store = db.createObjectStore(STORE_RECORD_TAILS, { keyPath: 'scoped_key' });
          store.createIndex('by_scope', 'scope_key', { unique: false });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error ?? new Error('IndexedDB open failed'));
    } catch (err) {
      reject(err);
    }
  });
}

function idbReq<T>(req: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error ?? new Error('IndexedDB request failed'));
  });
}

function idbTxComplete(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error('IndexedDB transaction failed'));
    tx.onabort = () => reject(tx.error ?? new Error('IndexedDB transaction aborted'));
  });
}

export class SessionLedgerPersistence {
  private db: IDBDatabase | null = null;
  private degraded = false;
  private flushTimer: ReturnType<typeof setTimeout> | null = null;
  private unsubscribeStore: (() => void) | null = null;
  private started = false;
  private flushing = false;
  private pendingFlush = false;
  private dirtySessionIds = new Set<string>();
  private dirtyTombstones = new Set<string>();
  private metaDirty = false;
  private knownTailBytesBySession = new Map<string, number>();
  private lastGcAt = 0;
  private lastGcDayKey: string | null = null;
  private dirtySinceLastGc = 0;
  private readonly scopeKey: string;
  private readonly idbFactory: IDBFactory | undefined;

  constructor(options: { scopeKey?: string; idbFactory?: IDBFactory | null } = {}) {
    this.scopeKey = options.scopeKey ?? resolveLedgerScopeKey();
    this.idbFactory =
      options.idbFactory !== undefined
        ? options.idbFactory ?? undefined
        : typeof globalThis !== 'undefined' && 'indexedDB' in globalThis
          ? globalThis.indexedDB
          : undefined;
  }

  private degradeSilently(): void {
    this.degraded = true;
    this.db = null;
    useSessionLedgerStore.getState().setPersistenceMode('degraded_memory_only');
  }

  private async ensureDb(): Promise<IDBDatabase | null> {
    if (this.degraded) return null;
    if (this.db) return this.db;
    if (!this.idbFactory) {
      this.degradeSilently();
      return null;
    }
    try {
      this.db = await openLedgerDatabase(this.idbFactory);
      useSessionLedgerStore.getState().setPersistenceMode('indexeddb');
      return this.db;
    } catch {
      this.degradeSilently();
      return null;
    }
  }

  async hydrate(): Promise<{ hydratedCount: number; degraded: boolean }> {
    const db = await this.ensureDb();
    if (!db) return { hydratedCount: 0, degraded: true };

    try {
      const tx = db.transaction([STORE_META, STORE_SESSIONS, STORE_RECORD_TAILS], 'readonly');
      const metaReq = tx.objectStore(STORE_META).get(this.scopeKey) as IDBRequest<
        PersistedMetaRow | undefined
      >;
      const headsReq = tx
        .objectStore(STORE_SESSIONS)
        .index('by_scope')
        .getAll(this.scopeKey) as IDBRequest<PersistedSessionHeadRow[]>;
      const tailsReq = tx
        .objectStore(STORE_RECORD_TAILS)
        .index('by_scope')
        .getAll(this.scopeKey) as IDBRequest<PersistedRecordTailRow[]>;

      const [meta, heads, tails] = await Promise.all([
        idbReq(metaReq),
        idbReq(headsReq),
        idbReq(tailsReq),
      ]);
      await idbTxComplete(tx);

      const tailBySid = new Map<string, PersistedRecordTailRow>();
      this.knownTailBytesBySession.clear();
      for (const tail of tails) {
        if (tail.scope_key === this.scopeKey && tail.session_id) {
          tailBySid.set(tail.session_id, tail);
          this.knownTailBytesBySession.set(tail.session_id, Math.max(0, tail.tailBytes ?? 0));
        }
      }
      this.lastGcDayKey = meta?.last_gc_day_key ?? null;

      const entries: SessionLedgerEntry[] = [];
      for (const head of heads) {
        if (head.scope_key !== this.scopeKey || !head.session_id) continue;
        const tail = tailBySid.get(head.session_id);
        const scopedItems = tail ? filterRecordsForSession(tail.items, head.session_id) : [];
        entries.push({
          sessionId: head.session_id,
          dayKey: head.dayKey,
          viewedDayKey: head.viewedDayKey,
          lastViewedAt: head.lastViewedAt,
          syncState: 'hydrated',
          watermark: {
            ...head.watermark,
            dispatchRev: typeof head.watermark?.dispatchRev === 'number' ? head.watermark.dispatchRev : 0,
          },
          runtime: head.runtime,
          records: {
            items: scopedItems,
            hasOlder: Boolean(tail?.hasOlder),
            loaded: scopedItems.length > 0,
            windowKind: scopedItems.length > 0 ? 'hydrated_tail' : null,
          },
          queue: head.queue,
          inbox: head.inbox,
          dispatches: head.dispatches
            ? {
                ...head.dispatches,
                dispatchRev:
                  typeof head.dispatches.dispatchRev === 'number'
                    ? head.dispatches.dispatchRev
                    : head.dispatches.dispatch_rev ?? 0,
              }
            : {
                ...emptySessionDispatchesProjection(),
                dispatchRev: 0,
                loaded: false,
              },
          optimistic: Array.isArray(head.optimistic) ? head.optimistic : [],
          lastObservedUserSeq: head.lastObservedUserSeq ?? 0,
          checkingStalled: false,
          hasDraft: Boolean(head.hasDraft),
          pendingDraftPrefill: null,
        });
      }

      if (entries.length > 0) {
        useSessionLedgerStore
          .getState()
          .hydrateFromPersistence(entries, meta?.server_boot_id ?? null);
      }
      return { hydratedCount: entries.length, degraded: false };
    } catch {
      this.degradeSilently();
      return { hydratedCount: 0, degraded: true };
    }
  }

  async flushNow(options: { forceFullGc?: boolean } = {}): Promise<boolean> {
    if (this.flushing) {
      this.pendingFlush = true;
      return true;
    }
    const db = await this.ensureDb();
    if (!db) return false;

    this.flushing = true;
    try {
      return await withCrossTabLedgerLock(this.scopeKey, () =>
        this.executeFlushLocked(db, options)
      );
    } finally {
      this.flushing = false;
      if (this.pendingFlush && !this.degraded && this.started) {
        this.pendingFlush = false;
        this.scheduleFlush();
      } else {
        this.pendingFlush = false;
      }
    }
  }

  private async executeFlushLocked(
    db: IDBDatabase,
    options: { forceFullGc?: boolean }
  ): Promise<boolean> {
    const state = useSessionLedgerStore.getState();
    const entries = Object.values(state.sessionsById);
    const now = Date.now();
    const todayKey = localDayKey(now);

    const hasExplicitDirty =
      this.dirtySessionIds.size > 0 || this.dirtyTombstones.size > 0 || this.metaDirty;
    // 未启动增量订阅时显式调用 flushNow()，按全量内存条目刷盘；启动后仅刷本批次脏集合
    const batchDirtyIds = hasExplicitDirty
      ? new Set(this.dirtySessionIds)
      : !this.started
        ? new Set(entries.map((e) => e.sessionId))
        : new Set<string>();
    const batchTombstones = new Set<string>(this.dirtyTombstones);
    for (const sid of Object.keys(state.tombstonedSessionIds)) {
      batchTombstones.add(sid);
    }
    const batchMetaDirty = this.metaDirty || !this.started || this.lastGcDayKey !== todayKey;

    if (
      batchDirtyIds.size === 0 &&
      batchTombstones.size === 0 &&
      !batchMetaDirty &&
      !options.forceFullGc
    ) {
      return true;
    }

    this.dirtySessionIds.clear();
    this.dirtyTombstones.clear();
    this.metaDirty = false;
    this.dirtySinceLastGc += batchDirtyIds.size;

    let quotaPressureHigh = false;
    try {
      if (typeof navigator !== 'undefined' && navigator.storage?.estimate) {
        const est = await navigator.storage.estimate();
        if (est.quota && est.usage && est.usage / est.quota > 0.8) {
          quotaPressureHigh = true;
        }
      }
    } catch {
      /* ignore storage estimate errors */
    }

    const totalKnownTailBytes = [...this.knownTailBytesBySession.values()].reduce(
      (acc, n) => acc + n,
      0
    );
    const needsFullGc = Boolean(
      options.forceFullGc ||
        quotaPressureHigh ||
        this.lastGcDayKey !== todayKey ||
        this.lastGcAt === 0 ||
        now - this.lastGcAt >= FULL_GC_INTERVAL_MS ||
        this.dirtySinceLastGc >= DIRTY_GC_THRESHOLD ||
        this.knownTailBytesBySession.size > LEDGER_MAX_RECORD_TAILS ||
        totalKnownTailBytes > LEDGER_MAX_BYTES
    );

    let existingPersistedHeads: PersistedSessionHeadRow[] | undefined;
    if (needsFullGc) {
      // 仅在必要 GC 周期读取一次 heads 索引（严禁每次 500ms 刷盘全表 getAll 30MB record_tails！）
      try {
        const readTx = db.transaction([STORE_SESSIONS], 'readonly');
        const dbHeads = await idbReq(
          readTx
            .objectStore(STORE_SESSIONS)
            .index('by_scope')
            .getAll(this.scopeKey) as IDBRequest<PersistedSessionHeadRow[]>
        );
        await idbTxComplete(readTx);
        existingPersistedHeads = dbHeads.filter(
          (h) => h.scope_key === this.scopeKey && Boolean(h.session_id)
        );
        this.lastGcAt = now;
        this.lastGcDayKey = todayKey;
        this.dirtySinceLastGc = 0;
      } catch {
        this.degradeSilently();
        return false;
      }
    }

    const snapshot = buildControlledPersistenceSnapshot(entries, {
      scopeKey: this.scopeKey,
      activeSessionId: state.activeSessionId,
      todayKey,
      quotaPressureHigh,
      nowMs: now,
      existingPersistedTailBytesBySession: this.knownTailBytesBySession,
      tombstonedSessionIds: batchTombstones,
      existingPersistedHeads,
      dirtySessionIds: batchDirtyIds,
    });

    try {
      const tx = db.transaction([STORE_META, STORE_SESSIONS, STORE_RECORD_TAILS], 'readwrite');
      const metaStore = tx.objectStore(STORE_META);
      const headStore = tx.objectStore(STORE_SESSIONS);
      const tailStore = tx.objectStore(STORE_RECORD_TAILS);

      if (batchMetaDirty || needsFullGc) {
        metaStore.put({
          scope_key: this.scopeKey,
          server_boot_id: state.serverBootId,
          last_gc_day_key: todayKey,
          updated_at: now,
        } satisfies PersistedMetaRow);
      }

      for (const sid of snapshot.deleteSessionIds) {
        const sk = scopedKey(this.scopeKey, sid);
        headStore.delete(sk);
        tailStore.delete(sk);
        this.knownTailBytesBySession.delete(sid);
      }
      for (const sid of snapshot.evictTailSessionIds) {
        tailStore.delete(scopedKey(this.scopeKey, sid));
        this.knownTailBytesBySession.delete(sid);
      }
      for (const head of snapshot.heads) {
        headStore.put(head);
      }
      for (const tail of snapshot.tails) {
        tailStore.put(tail);
        this.knownTailBytesBySession.set(tail.session_id, tail.tailBytes);
      }

      await idbTxComplete(tx);
      if (batchTombstones.size > 0) {
        useSessionLedgerStore.getState().ackSessionTombstones([...batchTombstones]);
      }
      return true;
    } catch {
      this.degradeSilently();
      return false;
    }
  }

  private scheduleFlush(): void {
    if (this.degraded || !this.started) return;
    if (this.flushTimer !== null) clearTimeout(this.flushTimer);
    this.flushTimer = setTimeout(() => {
      this.flushTimer = null;
      void this.flushNow();
    }, FLUSH_DEBOUNCE_MS);
  }

  start(): void {
    if (this.started) return;
    this.started = true;
    this.unsubscribeStore = useSessionLedgerStore.subscribe((state, prevState) => {
      if (this.degraded) return;
      let hasChange = false;

      if (state.serverBootId !== prevState.serverBootId) {
        this.metaDirty = true;
        hasChange = true;
      }

      if (state.activeSessionId !== prevState.activeSessionId) {
        if (prevState.activeSessionId && state.sessionsById[prevState.activeSessionId]) {
          this.dirtySessionIds.add(prevState.activeSessionId);
          hasChange = true;
        }
        if (state.activeSessionId && state.sessionsById[state.activeSessionId]) {
          this.dirtySessionIds.add(state.activeSessionId);
          hasChange = true;
        }
      }

      if (state.sessionsById !== prevState.sessionsById) {
        for (const [sid, entry] of Object.entries(state.sessionsById)) {
          if (entry !== prevState.sessionsById[sid]) {
            this.dirtySessionIds.add(sid);
            hasChange = true;
          }
        }
      }

      if (state.tombstonedSessionIds !== prevState.tombstonedSessionIds) {
        for (const sid of Object.keys(state.tombstonedSessionIds)) {
          if (!(sid in prevState.tombstonedSessionIds)) {
            this.dirtyTombstones.add(sid);
            this.dirtySessionIds.delete(sid);
            hasChange = true;
          }
        }
      }

      if (!hasChange) return;
      if (this.flushing) {
        this.pendingFlush = true;
        return;
      }
      this.scheduleFlush();
    });
  }

  stop(): void {
    if (!this.started) return;
    this.started = false;
    this.flushing = false;
    this.pendingFlush = false;
    this.dirtySessionIds.clear();
    this.dirtyTombstones.clear();
    this.metaDirty = false;
    if (this.unsubscribeStore) {
      this.unsubscribeStore();
      this.unsubscribeStore = null;
    }
    if (this.flushTimer !== null) {
      clearTimeout(this.flushTimer);
      this.flushTimer = null;
    }
    if (this.db) {
      try {
        this.db.close();
      } catch {
        /* ignore close error */
      }
      this.db = null;
    }
  }
}

let singletonPersistence: SessionLedgerPersistence | null = null;

export function getSessionLedgerPersistence(): SessionLedgerPersistence {
  if (!singletonPersistence) {
    singletonPersistence = new SessionLedgerPersistence();
  }
  return singletonPersistence;
}

export function resetSessionLedgerPersistence(): void {
  if (singletonPersistence) {
    singletonPersistence.stop();
    singletonPersistence = null;
  }
}
