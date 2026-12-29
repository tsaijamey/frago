/**
 * SettingsPage — category-tab layout.
 *
 * The old layout stacked every settings section in one tall column, forcing a
 * huge top-to-bottom scroll. Here a left category rail switches the right panel
 * so only one section renders at a time, bounding the vertical span by the
 * tallest single category. Styling matches the Claude Sessions page tokens.
 */

import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Gauge,
  KeyRound,
  Monitor,
  Inbox,
  Palette,
  Rocket,
  Info,
  Sparkles,
  type LucideIcon,
} from 'lucide-react';

import GeneralSettings, { type GeneralSubTab } from './GeneralSettings';
import ModelEfficiencySettings from './ModelEfficiencySettings';
import DesktopSettings from './DesktopSettings';
import AppearanceSettings from './AppearanceSettings';
import AboutSettings from './AboutSettings';
import TaskIngestionPanel from './TaskIngestionPanel';
import PromptCapabilitySettings from './PromptCapabilitySettings';
import PageHeader from '@/components/layout/PageHeader';
import {
  getHookReviewStatus,
  getInitStatus,
  getModelRankings,
  getProfiles,
  getTaskIngestion,
} from '../../api/client';
import { getWebSocketClient, MessageType } from '@/api/websocket';
import {
  partitionModelRankingItems,
  projectProxyPathAdvisory,
  shouldShowSettingsProxyBadge,
} from '@/ontology/readonlyProjection';

interface SettingsPageProps {
  onOpenInitWizard?: () => void;
  /** OS 2.0 内嵌态：收敛顶部重复大标题，将「首次设置向导」轻按钮下沉至左侧 7 项导航底部。 */
  compactInV2?: boolean;
}

type TabId = 'capability' | 'general' | 'models' | 'desktop' | 'channels' | 'appearance' | 'about';

const VALID_TABS = new Set<TabId>([
  'capability',
  'general',
  'models',
  'desktop',
  'channels',
  'appearance',
  'about',
]);

const VALID_GENERAL_SUBS = new Set<GeneralSubTab>(['harnesses', 'sidecar', 'profiles']);

function parseSettingsHashRoute(): { tab: TabId | null; sub: GeneralSubTab | null } {
  if (typeof window === 'undefined') return { tab: null, sub: null };
  const rawHash = window.location.hash || '';
  const cleaned = rawHash.replace(/^#/, '');
  const [pathPart, queryPart] = cleaned.split('?');

  let tab: TabId | null = null;
  let sub: GeneralSubTab | null = null;

  if (queryPart) {
    const params = new URLSearchParams(queryPart);
    const qTab = params.get('tab')?.trim();
    if (qTab && VALID_TABS.has(qTab as TabId)) {
      tab = qTab as TabId;
    }
    const qSub = params.get('sub')?.trim();
    if (qSub && VALID_GENERAL_SUBS.has(qSub as GeneralSubTab)) {
      sub = qSub as GeneralSubTab;
    }
  }

  // 兼容 #/settings/desktop 或 #settings/general/sidecar 形态
  if (!tab && pathPart) {
    const parts = pathPart.split('/').filter(Boolean);
    if (parts[0] === 'settings' && parts[1] && VALID_TABS.has(parts[1] as TabId)) {
      tab = parts[1] as TabId;
      if (!sub && parts[2] && VALID_GENERAL_SUBS.has(parts[2] as GeneralSubTab)) {
        sub = parts[2] as GeneralSubTab;
      }
    }
  }

  return { tab, sub };
}

/** What each panel gets to render with — page props plus the cross-panel wiring. */
interface PanelContext extends SettingsPageProps {
  /** Jump to the model-profile editor, which lives in the general panel. */
  onConfigureProfile: () => void;
  /** Bumped each time that jump happens, so the general panel can open its
   *  profile dialog on arrival instead of leaving the user to find it. */
  profileSignal: number;
  /** Optional target sub-tab request for GeneralSettings (e.g. sidecar / harnesses). */
  generalSubTabSignal: { tab: GeneralSubTab; seq: number } | null;
  /** Jump from Desktop or Models settings into a specific sub-tab of General settings. */
  onOpenGeneralSubTab: (sub: GeneralSubTab) => void;
  /** Keep the left nav active-model badge in sync when the Models panel refreshes. */
  onActiveModelCountChange: (count: number) => void;
  /** Keep the left nav proxy-advisory dot in sync when the Models panel rechecks. */
  onProxyAdvisoryBadgeChange: (show: boolean) => void;
}

interface TabDef {
  id: TabId;
  Icon: LucideIcon;
  render: (ctx: PanelContext) => JSX.Element;
}

// Capability leads, and is the default panel: the settings page's first answer
// should be "is frago working right now", not "here is a pile to manage".
const TABS: TabDef[] = [
  {
    id: 'capability',
    Icon: Sparkles,
    render: ({ onConfigureProfile }) => (
      <PromptCapabilitySettings onConfigureProfile={onConfigureProfile} />
    ),
  },
  {
    id: 'general',
    Icon: KeyRound,
    render: ({ profileSignal, generalSubTabSignal }) => (
      <GeneralSettings
        openProfilesSignal={profileSignal}
        subTabSignal={generalSubTabSignal}
      />
    ),
  },
  {
    id: 'models',
    Icon: Gauge,
    render: ({
      onOpenGeneralSubTab,
      onActiveModelCountChange,
      onProxyAdvisoryBadgeChange,
    }) => (
      <ModelEfficiencySettings
        onOpenGeneralSubTab={onOpenGeneralSubTab}
        onActiveModelCountChange={onActiveModelCountChange}
        onProxyAdvisoryBadgeChange={onProxyAdvisoryBadgeChange}
      />
    ),
  },
  {
    id: 'desktop',
    Icon: Monitor,
    render: ({ onOpenGeneralSubTab }) => (
      <DesktopSettings onOpenGeneralSubTab={onOpenGeneralSubTab} />
    ),
  },
  { id: 'channels', Icon: Inbox, render: () => <TaskIngestionPanel /> },
  { id: 'appearance', Icon: Palette, render: () => <AppearanceSettings /> },
  { id: 'about', Icon: Info, render: () => <AboutSettings /> },
];

export default function SettingsPage({
  onOpenInitWizard,
  compactInV2 = false,
}: SettingsPageProps) {
  const { t, i18n } = useTranslation();
  const isZh = i18n.language?.startsWith('zh');
  const [active, setActive] = useState<TabId>(() => parseSettingsHashRoute().tab ?? 'capability');
  const [profileSignal, setProfileSignal] = useState(0);
  const [generalSubTabSignal, setGeneralSubTabSignal] = useState<{
    tab: GeneralSubTab;
    seq: number;
  } | null>(() => {
    const initial = parseSettingsHashRoute();
    return initial.tab === 'general' && initial.sub ? { tab: initial.sub, seq: 1 } : null;
  });
  const [profileCount, setProfileCount] = useState<number | null>(null);
  const [modelCount, setModelCount] = useState<number | null>(null);
  const [channelCount, setChannelCount] = useState<number | null>(null);
  const [capabilityWarn, setCapabilityWarn] = useState(false);
  const [modelsProxyWarn, setModelsProxyWarn] = useState(false);

  const selectTab = useCallback((nextTab: TabId, sub?: GeneralSubTab) => {
    setActive(nextTab);
    if (nextTab === 'general' && sub) {
      setGeneralSubTabSignal((prev) => ({ tab: sub, seq: (prev?.seq ?? 0) + 1 }));
    }
    if (typeof window !== 'undefined') {
      const nextHash =
        nextTab === 'general' && sub
          ? `#/settings?tab=general&sub=${sub}`
          : `#/settings?tab=${nextTab}`;
      if (window.location.hash !== nextHash) {
        window.history.replaceState(
          null,
          '',
          `${window.location.pathname}${window.location.search}${nextHash}`
        );
      }
    }
  }, []);

  // 响应外部通过 #/settings?tab=desktop 或 #/settings?tab=general&sub=sidecar 发起的跳转
  useEffect(() => {
    const syncFromHash = () => {
      const { tab, sub } = parseSettingsHashRoute();
      if (tab) {
        setActive(tab);
        if (tab === 'general' && sub) {
          setGeneralSubTabSignal((prev) => ({ tab: sub, seq: (prev?.seq ?? 0) + 1 }));
        }
      }
    };
    window.addEventListener('hashchange', syncFromHash);
    window.addEventListener('popstate', syncFromHash);
    return () => {
      window.removeEventListener('hashchange', syncFromHash);
      window.removeEventListener('popstate', syncFromHash);
    };
  }, []);

  const handleConfigureProfile = () => {
    setProfileSignal((n) => n + 1);
    selectTab('general');
  };

  const handleOpenGeneralSubTab = useCallback(
    (sub: GeneralSubTab) => {
      selectTab('general', sub);
    },
    [selectTab]
  );

  const activeTab = TABS.find((tab) => tab.id === active) ?? TABS[0];

  const refreshNavBadges = useCallback(() => {
    getProfiles()
      .then((res) => setProfileCount(res.profiles.length))
      .catch(() => {});
    getModelRankings()
      .then((res) => {
        const partitioned = partitionModelRankingItems(
          res.items ?? [],
          res.unavailable_items ?? [],
          Array.isArray(res.summary?.subscribed_harnesses)
            ? res.summary.subscribed_harnesses
            : null,
        );
        setModelCount(partitioned.readyItems.length);
        setModelsProxyWarn(
          shouldShowSettingsProxyBadge(projectProxyPathAdvisory(res.proxy_advisory)),
        );
      })
      .catch(() => {});
    getTaskIngestion()
      .then((res) => setChannelCount(res.channels.length))
      .catch(() => {});
    getHookReviewStatus()
      .then((res) => {
        const st = res.lightagent?.status;
        setCapabilityWarn(st === 'not_configured' || st === 'no_key');
      })
      .catch(() => {});
  }, []);

  // 页头的计数写正在跑的 frago 版本。取的是 About 面板已在用的初始化状态接口，
  // 不另开接口；取不到就不写，页头只剩标题。
  const [version, setVersion] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    getInitStatus()
      .then((status) => {
        if (alive) setVersion(status.current_frago_version || null);
      })
      .catch(() => {});
    refreshNavBadges();
    return () => {
      alive = false;
    };
  }, [refreshNavBadges]);

  useEffect(() => {
    refreshNavBadges();
  }, [active, refreshNavBadges]);

  useEffect(() => {
    const ws = getWebSocketClient();
    return ws.on(MessageType.DATA_PROXY_ADVISORY_UPDATED, (msg) => {
      const payload = (msg.data ?? msg) as Record<string, unknown>;
      setModelsProxyWarn(
        shouldShowSettingsProxyBadge(
          projectProxyPathAdvisory(payload.proxy_advisory ?? payload),
        ),
      );
    });
  }, []);

  const badgeFor = (id: TabId): number | null => {
    if (id === 'general') return profileCount;
    if (id === 'models') return modelCount;
    if (id === 'channels') return channelCount;
    return null;
  };

  return (
    /* 页头补回来了，跟其余几页同一条 52px 的统一页头：标题「Settings」加版本号，只有一行。
       从前去掉它，是因为那一版页头是大标题压一句「配置 frago 功能」，占掉七十多像素又没说
       什么；统一页头没有第二行，这个理由不在了，而少了它，这一页是全站唯一顶上没有名字的。 */
    <div className="flex h-full min-h-0 flex-col">
      {!compactInV2 ? (
        <PageHeader
          title={t('settings.title')}
          meta={version ? t('settings.headerMeta', { version }) : undefined}
          secondary={
            onOpenInitWizard ? (
              <button
                type="button"
                onClick={onOpenInitWizard}
                data-testid="settings-open-setup-flow"
                title={t('settings.openSetupFlowHint')}
                className="page-header-btn"
              >
                <Rocket size={13} strokeWidth={1.6} />
                <span>{t('settings.openSetupFlow')}</span>
              </button>
            ) : undefined
          }
        />
      ) : null}
      {/* 页头以下两栏：二级菜单钉住不动，只有右侧正文自己滚。 */}
      <div className="settings-layout">
        <nav className="settings-nav" aria-label={t('settings.title')}>
          {TABS.map((tab) => {
            const count = badgeFor(tab.id);
            return (
              <button
                key={tab.id}
                type="button"
                className={`settings-nav-item ${tab.id === active ? 'active' : ''}`}
                data-testid={`settings-nav-${tab.id}`}
                onClick={() => selectTab(tab.id)}
                /* 描述搬到了右侧面板的标题下面。这里留一份 title，
                   鼠标停住时仍然读得到，不必先点进去才知道这一项管什么。 */
                title={t(`settings.tabDesc.${tab.id}`)}
                aria-current={tab.id === active ? 'true' : undefined}
              >
                <tab.Icon size={15} strokeWidth={1.5} className="settings-nav-icon" />
                <span className="settings-nav-label">{t(`settings.tabs.${tab.id}`)}</span>
                {tab.id === 'capability' && capabilityWarn && (
                  <span
                    className="settings-nav-badge warn"
                    title={isZh ? '需要配置模型或 API 密钥' : 'Model profile or API key needed'}
                    data-testid="settings-capability-warn"
                  >
                    !
                  </span>
                )}
                {tab.id === 'models' && modelsProxyWarn && (
                  <span
                    className="settings-nav-dot-warn"
                    title={t('settings.models.proxyAdvisory.navBadgeHint')}
                    aria-label={t('settings.models.proxyAdvisory.navBadgeHint')}
                    data-testid="settings-models-proxy-badge"
                  />
                )}
                {count !== null && <span className="settings-nav-badge">{count}</span>}
              </button>
            );
          })}
          {compactInV2 && onOpenInitWizard ? (
            <div className="settings-nav-footer">
              <button
                type="button"
                onClick={onOpenInitWizard}
                data-testid="settings-open-setup-flow"
                title={t('settings.openSetupFlowHint')}
                className="settings-nav-item settings-nav-wizard-btn"
              >
                <Rocket size={14} strokeWidth={1.6} className="settings-nav-icon" />
                <span className="settings-nav-label">{t('settings.openSetupFlow')}</span>
              </button>
              {version ? (
                <div className="settings-nav-version">
                  {t('settings.headerMeta', { version })}
                </div>
              ) : null}
            </div>
          ) : null}
        </nav>

        <section className="settings-panel">
          <div className="settings-panel-inner">
            <div className="settings-panel-head">
              <h2 className="settings-panel-title">{t(`settings.tabs.${active}`)}</h2>
              <p className="settings-panel-desc">{t(`settings.tabDesc.${active}`)}</p>
            </div>
            <div className="settings-panel-body">
              {activeTab.render({
                onOpenInitWizard,
                onConfigureProfile: handleConfigureProfile,
                profileSignal,
                generalSubTabSignal,
                onOpenGeneralSubTab: handleOpenGeneralSubTab,
                onActiveModelCountChange: setModelCount,
                onProxyAdvisoryBadgeChange: setModelsProxyWarn,
              })}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
