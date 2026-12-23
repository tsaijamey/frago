import { useCallback, useEffect, useRef, useState } from 'react';
import { useAppStore } from '@/stores/appStore';
import { readRawLocationUiParams, useUiVersionStore } from '@/stores/uiVersionStore';
import { isApiReady, getApiMode, waitForApi } from '@/api';
import { getInitStatus } from '@/api/client';
import { RECONNECTED_EVENT, useConnectionStore } from '@/api/connection';
import { useDataSync } from '@/hooks/useDataSync';
import { useHashRoute } from '@/hooks/useHashRoute';
import { FILE_PINS_SYNC_TICK_KEY, useFilePins } from '@/stores/filePins';
import { RECIPE_APP_PINS_SYNC_TICK_KEY, useRecipeAppPins } from '@/stores/recipeAppPins';
import { warmupAgentClients } from '@/hooks/useAgentClients';
import { getSessionLedgerPersistence } from '@/services/sessionLedgerDb';
import { getSessionSyncEngine } from '@/services/sessionSyncEngine';

// Layout - New admin panel layout with sidebar
import MainLayout from '@/components/layout/MainLayout';
import PageHost from '@/components/layout/PageHost';
import OsV2Shell from '@/components/osV2/OsV2Shell';

// UI
import { ToastContainer } from '@/components/ui/Toast';
import ReconnectOverlay from '@/components/ui/ReconnectOverlay';

// Init wizard
import { InitWizardPage, UnconfiguredModelBanner } from '@/components/init';

function App() {
  const { loadConfig } = useAppStore();
  const uiVersion = useUiVersionStore((state) => state.uiVersion);
  const v2BgPreset = useUiVersionStore((state) => state.v2BgPreset);
  const syncUiFromLocation = useUiVersionStore((state) => state.syncFromLocation);
  const [apiReady, setApiReady] = useState(isApiReady());
  const [initCompleted, setInitCompleted] = useState<boolean | null>(null);
  const reachable = useConnectionStore((state) => state.reachable);

  // 首屏加载屏等首屏初始化落定或断连遮罩接管后再撤，避免服务缓慢时露出黑底空窗。
  useEffect(() => {
    const readyToReveal =
      initCompleted !== null || !reachable || (getApiMode() !== 'http' && apiReady);
    if (!readyToReveal) return;
    const hide = (window as unknown as { fragoHideLoading?: () => void }).fragoHideLoading;
    if (typeof hide === 'function') {
      hide();
    }
  }, [initCompleted, reachable, apiReady]);

  // Subscribe to WebSocket data push for real-time updates
  useDataSync();

  // 启动 L3 受控浏览器持久化账本（冷启动秒回填 + 四道 GC）与 L2 全局唯一实时同步引擎（PM-RELEASE-20261216-SESSION-LEDGER-3）
  useEffect(() => {
    if (getApiMode() !== 'http') return;
    const persistence = getSessionLedgerPersistence();
    const engine = getSessionSyncEngine();
    engine.start();
    persistence.start();
    void persistence.hydrate().then(({ hydratedCount }) => {
      if (hydratedCount > 0) {
        void engine.reconcileHotSessions();
      }
    });
    return () => {
      persistence.stop();
      engine.stop();
    };
  }, []);

  // 地址栏 ↔ 当前页面双向对齐：刷新停在原处，后退键退得回去，链接发得出去。
  useHashRoute();

  const lastConsumedLocationRef = useRef<{ ui: string | null; bg: string | null }>(
    readRawLocationUiParams()
  );

  // 同步响应 URL/Hash 查询串中的 ?ui=v1|v2 与 ?bg=... 直达参数（仅当参数本身变化时消费，绝不重复消费静态残留）
  useEffect(() => {
    const initialRaw = readRawLocationUiParams();
    lastConsumedLocationRef.current = initialRaw;
    syncUiFromLocation();
    const onUrlChange = () => {
      const nextRaw = readRawLocationUiParams();
      const prevRaw = lastConsumedLocationRef.current;
      const uiChanged = nextRaw.ui !== prevRaw.ui;
      const bgChanged = nextRaw.bg !== prevRaw.bg;
      lastConsumedLocationRef.current = nextRaw;
      if (!uiChanged && !bgChanged) return;
      syncUiFromLocation({ applyUi: uiChanged, applyBg: bgChanged });
    };
    window.addEventListener('hashchange', onUrlChange);
    window.addEventListener('popstate', onUrlChange);
    return () => {
      window.removeEventListener('hashchange', onUrlChange);
      window.removeEventListener('popstate', onUrlChange);
    };
  }, [syncUiFromLocation]);

  // 当通过 UI 主动切换版本/背景并由 replaceState 清理 URL 残留参数后，同步刷新已消费快照，
  // 确保后续用户若手动在地址栏重新附带同一 ?ui= / ?bg= 参数时仍能正常响应。
  useEffect(() => {
    lastConsumedLocationRef.current = readRawLocationUiParams();
  }, [uiVersion, v2BgPreset]);

  const bootstrapHttpApp = useCallback(async () => {
    try {
      await waitForApi();
      setApiReady(true);
      await loadConfig();
      void useFilePins.getState().load();
      void useRecipeAppPins.getState().load();
      // 启动期空闲静默预热本机客户端清单，确保首次打开新建任务弹窗即 0ms 亮出可用内核
      const scheduleWarmup = () => {
        void warmupAgentClients();
      };
      if (typeof window !== 'undefined' && typeof window.requestIdleCallback === 'function') {
        window.requestIdleCallback(scheduleWarmup, { timeout: 1500 });
      } else {
        setTimeout(scheduleWarmup, 120);
      }

      // Check init status after API is ready
      try {
        const initStatus = await getInitStatus();
        setInitCompleted(initStatus.init_completed);
      } catch (err) {
        console.warn('Failed to check init status:', err);
        // If check fails, assume completed to avoid blocking
        setInitCompleted(true);
      }
    } catch (error) {
      console.error('Failed to connect to web service:', error);
    }
  }, [loadConfig]);

  useEffect(() => {
    const mode = getApiMode();
    console.log('API mode:', mode);

    if (mode === 'http') {
      void bootstrapHttpApp();
      return;
    }

    // pywebview mode - check if already ready
    if (isApiReady()) {
      setApiReady(true);
      loadConfig();
      return;
    }

    // Listen for pywebview ready event
    const handleReady = () => {
      console.log('pywebview ready');
      setApiReady(true);
      loadConfig();
    };

    window.addEventListener('pywebviewready', handleReady);
    return () => window.removeEventListener('pywebviewready', handleReady);
  }, [bootstrapHttpApp, loadConfig]);

  // 若首屏打开时本地服务尚未启动（initCompleted 仍为 null），待终端唤醒服务并触发
  // RECONNECTED_EVENT 后自动完成首屏初始化，无需用户手动按 F5 刷新页面。
  useEffect(() => {
    if (initCompleted !== null || getApiMode() !== 'http') return;
    const onReconnected = () => {
      void bootstrapHttpApp();
    };
    window.addEventListener(RECONNECTED_EVENT, onReconnected);
    return () => window.removeEventListener(RECONNECTED_EVENT, onReconnected);
  }, [bootstrapHttpApp, initCompleted]);

  useEffect(() => {
    if (getApiMode() !== 'http') return;
    let syncTimer: ReturnType<typeof setTimeout> | null = null;
    const scheduleSyncAll = () => {
      if (syncTimer !== null) clearTimeout(syncTimer);
      syncTimer = setTimeout(() => {
        syncTimer = null;
        void useFilePins.getState().load();
        void useRecipeAppPins.getState().load();
      }, 250);
    };
    const onVisibility = () => {
      if (!document.hidden) scheduleSyncAll();
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === FILE_PINS_SYNC_TICK_KEY) {
        void useFilePins.getState().load();
      } else if (e.key === RECIPE_APP_PINS_SYNC_TICK_KEY) {
        void useRecipeAppPins.getState().load();
      }
    };
    window.addEventListener('focus', scheduleSyncAll);
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('storage', onStorage);
    window.addEventListener(RECONNECTED_EVENT, scheduleSyncAll);
    return () => {
      if (syncTimer !== null) clearTimeout(syncTimer);
      window.removeEventListener('focus', scheduleSyncAll);
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('storage', onStorage);
      window.removeEventListener(RECONNECTED_EVENT, scheduleSyncAll);
    };
  }, []);

  // Handle init wizard completion
  const handleInitComplete = () => {
    setInitCompleted(true);
  };

  // Debug info
  useEffect(() => {
    console.log('App mounted, apiReady:', apiReady);
  }, [apiReady]);

  // Show init wizard page inside MainLayout if not completed (matching #setup prototype)
  if (initCompleted === false) {
    return (
      <>
        <MainLayout>
          <InitWizardPage onComplete={handleInitComplete} />
        </MainLayout>
        <ToastContainer />
        <ReconnectOverlay />
      </>
    );
  }

  // Show loading while checking init status
  if (initCompleted === null) {
    return <ReconnectOverlay />; // 加载屏在 index.html 里，服务这时没起来就只有这张卡
  }

  // Show main app if init completed
  return (
    <>
      {uiVersion === 'v2' ? (
        <OsV2Shell onOpenInitWizard={() => setInitCompleted(false)} />
      ) : (
        <MainLayout>
          <UnconfiguredModelBanner onOpenInitWizard={() => setInitCompleted(false)} />
          <PageHost onOpenInitWizard={() => setInitCompleted(false)} />
        </MainLayout>
      )}

      <ToastContainer />

      {/* 本机服务不在时盖住整页——放在最后，保证盖在弹窗与 toast 之上 */}
      <ReconnectOverlay />
    </>
  );
}

export default App;
