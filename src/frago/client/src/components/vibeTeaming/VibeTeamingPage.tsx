/**
 * VibeTeamingPage — 「远程协助」（Remote Assist · `#/assist` & `#/assist/<code>`）。
 *
 * 严格遵循放行单 `PM-RELEASE-20261228-SOCIAL-ASSIST-1`（AC-06 / AC-09 / Bug-R8）：
 * - 首屏采用双角色分流卡：「请人帮我操作（被协助方）」vs「帮对方操作（协助方）」；
 * - 误贴 `fgw1_` 开头编码进入协助码输入框时即时中文/英文双语客观纠错拦截并禁用提交；
 * - 进行中顶部常驻：角色徽章、脱敏协助码 + 一键复制、链路健康胶囊（connected / transient_retrying /
 *   expired_or_invalid）、以及高辨识度「立即断开协助」红框按钮；
 * - `Bug-R8` 失效码自愈：命中 `expired_or_invalid` 或 404 时立即停轮询、亮红色自愈横幅 + 单一
 *   「结束并清理」一键出口；
 * - 协助方右栏：对方真实授权态横条 + 3 枚快捷场景填词胶囊（仅预填不自动发送）+ 单一干净指令输入框。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Bot,
  Bug,
  Check,
  Copy,
  Eye,
  HandHelping,
  HelpCircle,
  Link2,
  LogOut,
  Plus,
  RefreshCw,
  ScreenShare,
  Send,
  Shield,
  Sparkles,
  UserPlus,
  Wrench,
} from 'lucide-react';

import './teams.css';
import RecordStream from '@/components/sessionWorkbench/RecordStream';
import { RecordOverrideContext, RecordVoiceContext } from '@/components/sessionWorkbench/RecordCard';
import Composer from '@/components/sessionWorkbench/Composer';
import { DecisionCardContext } from '@/components/sessionWorkbench/DecisionCard';
import { checkStalledIntents, resumeSessionQueueCommand } from '@/commands/sessionCommands';
import { isIntentActive, isQueueCircuitBreakerBlockReason } from '@/ontology/runtime';
import {
  isRelayHealthExpired,
  type RelayLinkHealthState,
} from '@/ontology/readonlyProjection';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import StartTeamPanel from '@/components/vibeTeaming/StartTeamPanel';
import { useWorkbenchRecords, type WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import { createStableWorkbenchNoticeSelector } from '@/selectors/sessionWorkbenchSelectors';
import { usePageStore } from '@/stores/pageStore';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { resolveComposerNotice } from '@/utils/workbenchNoticeCopy';
import { FAMILY_LABEL_KEY, useWorkbenchSessions } from '@/hooks/useWorkbenchSessions';
import { copyTextWithFallback } from '@/components/whisper/whisperUtils';
import {
  TeamError,
  joinTeam,
  leaveTeam,
  sendToPeer,
  usePeerRecords,
  useTeamState,
  type TeamBinding,
  type TeamTrouble,
} from '@/hooks/useTeam';
import IncomingRequest from './IncomingRequest';
import MyRulesBar from './MyRulesBar';
import { Prediction, type RulesSource } from './PeerTiers';
import RequestCard from './RequestCard';
import TeamAvatar from './TeamAvatar';
import TeamsGuide from './TeamsGuide';
import {
  FRAGO_DEFAULT_RULES,
  classifyTier,
  maskCode,
  maskCodes,
  maskCodesIn,
  parseRelayed,
  stepsFor,
  stepsForRelayed,
  verdictOf,
  type RequestProgress,
  type RequestRules,
  type RequestStep,
  type SentRequest,
} from './teamRequest';

const ICON = { size: 16, strokeWidth: 1.5 } as const;

const CODE_ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ';
const CODE_LENGTH = 10;

function cleanCode(raw: string): string {
  return raw
    .toUpperCase()
    .split('')
    .filter((ch) => CODE_ALPHABET.includes(ch))
    .join('')
    .slice(0, CODE_LENGTH);
}

function isFgwInviteCode(raw: string): boolean {
  return raw.trim().toLowerCase().startsWith('fgw1_');
}

function renderCompactLabel(full: string, short: string): React.ReactNode {
  if (!short || short === full) return full;
  const segments: { text: string; extra: boolean }[] = [];
  let fi = 0;
  let si = 0;
  while (fi < full.length && si < short.length) {
    if (full[fi] === short[si]) {
      if (segments.length > 0 && !segments[segments.length - 1].extra) {
        segments[segments.length - 1].text += full[fi];
      } else {
        segments.push({ text: full[fi], extra: false });
      }
      fi += 1;
      si += 1;
    } else {
      if (segments.length > 0 && segments[segments.length - 1].extra) {
        segments[segments.length - 1].text += full[fi];
      } else {
        segments.push({ text: full[fi], extra: true });
      }
      fi += 1;
    }
  }
  if (si === short.length) {
    if (fi < full.length) {
      if (segments.length > 0 && segments[segments.length - 1].extra) {
        segments[segments.length - 1].text += full.slice(fi);
      } else {
        segments.push({ text: full.slice(fi), extra: true });
      }
    }
    return segments.map((seg, idx) =>
      seg.extra ? (
        <span key={idx} className="ra-role-extra">
          {seg.text}
        </span>
      ) : (
        <span key={idx}>{seg.text}</span>
      )
    );
  }
  return (
    <>
      <span className="ra-role-full">{full}</span>
      <span className="ra-role-short">{short}</span>
    </>
  );
}

export interface VibeTeamingPageProps {
  /** 由 PageHost / OsV2Shell 显式透传当前活跃态，缺省回退 currentPage 判断以兼容单测。 */
  isActive?: boolean;
}

export default function VibeTeamingPage({ isActive }: VibeTeamingPageProps = {}) {
  const { t } = useTranslation();
  const currentPage = usePageStore((s) => s.currentPage);
  const currentAssistCode = usePageStore((s) => s.currentAssistCode);
  const setCurrentAssistCode = usePageStore((s) => s.setCurrentAssistCode);

  const isActivePage = isActive ?? currentPage === 'vibe_teaming';

  const { state, error: stateError, loading, reload } = useTeamState({ isActivePage });
  const [selected, setSelected] = useState<string | null>(() => currentAssistCode);
  const [guideOpen, setGuideOpen] = useState(false);
  const toggleGuide = useCallback(() => setGuideOpen((v) => !v), []);
  const [justSaved, setJustSaved] = useState<RequestRules | null>(null);
  const rules = justSaved ?? state?.request_rules ?? null;

  const active = useMemo(
    () => (state?.assists ?? state?.teams ?? []).filter((one) => one.active),
    [state]
  );

  // 支持从 `#/assist/<code>` 深链恢复选中场次，并在活跃列表变更时自动兜底
  useEffect(() => {
    if (active.length === 0) {
      setSelected(null);
      if (currentAssistCode !== null) setCurrentAssistCode(null);
      return;
    }
    if (currentAssistCode && active.some((one) => one.code === currentAssistCode)) {
      if (selected !== currentAssistCode) setSelected(currentAssistCode);
      return;
    }
    if (!selected || !active.some((one) => one.code === selected)) {
      const nextCode = active[0].code;
      setSelected(nextCode);
      setCurrentAssistCode(nextCode);
    }
  }, [active, selected, currentAssistCode, setCurrentAssistCode]);

  const handleSelectCode = useCallback(
    (code: string) => {
      setSelected(code);
      setCurrentAssistCode(code);
    },
    [setCurrentAssistCode]
  );

  const binding = active.find((one) => one.code === selected) ?? null;
  const codes = useMemo(
    () => (state?.assists ?? state?.teams ?? []).map((one) => one.code),
    [state]
  );

  if (loading) {
    return <div className="p-6 text-sm text-text-muted">{t('team.loading')}</div>;
  }

  if (stateError) {
    return <div className="p-6 text-sm text-accent-error">{stateError}</div>;
  }

  if (active.length === 0) {
    return <Intro onChanged={() => void reload({ force: true })} />;
  }

  return (
    <ActiveAssistWorkspace
      teams={active}
      binding={binding ?? active[0]}
      codes={codes}
      rules={rules}
      isActivePage={isActivePage}
      guideOpen={guideOpen}
      onToggleGuide={toggleGuide}
      onSelect={handleSelectCode}
      onChanged={() => void reload({ force: true })}
      onRulesSaved={(next) => {
        setJustSaved(next);
        void reload({ force: true }).then(() => setJustSaved(null));
      }}
    />
  );
}

/**
 * 进行中的远程协助双角色控制室容器。
 * 将 `usePeerRecords` 提升到此层，使顶栏健康胶囊、自愈横幅与右栏共享同一份熔断态。
 */
function ActiveAssistWorkspace({
  teams,
  binding,
  codes,
  rules,
  isActivePage,
  guideOpen,
  onToggleGuide,
  onSelect,
  onChanged,
  onRulesSaved,
}: {
  teams: TeamBinding[];
  binding: TeamBinding;
  codes: string[];
  rules: RequestRules | null;
  isActivePage: boolean;
  guideOpen: boolean;
  onToggleGuide: () => void;
  onSelect: (code: string) => void;
  onChanged: () => void;
  onRulesSaved: (rules: RequestRules) => void;
}) {
  const { t } = useTranslation();
  const [mobPane, setMobPane] = useState<'mine' | 'peer'>(
    binding.assist_role === 'helper' ? 'peer' : 'mine'
  );
  const [cleaningExpired, setCleaningExpired] = useState(false);
  const [leaving, setLeaving] = useState(false);

  useEffect(() => {
    setMobPane(binding.assist_role === 'helper' ? 'peer' : 'mine');
    setLeaving(false);
  }, [binding.code, binding.assist_role]);

  const peer = usePeerRecords(binding.code, {
    isActivePage: isActivePage && !leaving,
    relayHealth: binding.relay_health,
  });

  const effectiveHealth: RelayLinkHealthState = useMemo(() => {
    if (isRelayHealthExpired(binding.relay_health) || peer.expiredOrInvalid) {
      return 'expired_or_invalid';
    }
    if (
      binding.relay_health === 'transient_retrying' ||
      (binding.push_trouble && binding.push_trouble_transient) ||
      peer.trouble === 'relay_down' ||
      peer.trouble === 'busy'
    ) {
      return 'transient_retrying';
    }
    return 'connected';
  }, [
    binding.relay_health,
    binding.push_trouble,
    binding.push_trouble_transient,
    peer.expiredOrInvalid,
    peer.trouble,
  ]);

  const handleCleanupExpired = async () => {
    if (cleaningExpired) return;
    setCleaningExpired(true);
    setLeaving(true);
    try {
      await leaveTeam(binding.code);
      onChanged();
    } catch {
      setLeaving(false);
    } finally {
      setCleaningExpired(false);
    }
  };

  const isRequester = binding.assist_role === 'requester';
  const here = !!peer.status?.peer_present;

  return (
    <div className="ra-page" data-testid="ra-active-page">
      <TeamBar
        teams={teams}
        binding={binding}
        health={effectiveHealth}
        onSelect={onSelect}
        onChanged={onChanged}
        onLeaveStart={() => setLeaving(true)}
        onLeaveFailed={() => setLeaving(false)}
        guideOpen={guideOpen}
        onToggleGuide={onToggleGuide}
      />

      {guideOpen ? <TeamsGuide onHide={onToggleGuide} /> : null}

      {effectiveHealth === 'expired_or_invalid' ? (
        <div className="ra-health-banner is-err" data-testid="ra-expired-banner" role="alert">
          <div className="ra-health-banner-l">
            <AlertTriangle size={15} strokeWidth={1.7} />
            <span>{t('team.expiredBanner')}</span>
          </div>
          <button
            type="button"
            className="ra-disconnect-btn"
            data-testid="ra-cleanup-expired-btn"
            disabled={cleaningExpired}
            onClick={() => void handleCleanupExpired()}
          >
            {t('team.cleanupExpiredBtn')}
          </button>
        </div>
      ) : effectiveHealth === 'transient_retrying' ? (
        <div className="ra-health-banner is-retry" data-testid="ra-retrying-banner" role="status">
          <div className="ra-health-banner-l">
            <RefreshCw size={14} strokeWidth={1.6} className="cs-spin" />
            <span>{t('team.retryingBanner')}</span>
          </div>
        </div>
      ) : null}

      <div className="ra-mob-tabs" data-testid="ra-mob-tabs">
        <div className="ra-mob-seg" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={mobPane === 'mine'}
            className={mobPane === 'mine' ? 'on' : ''}
            data-testid="ra-mob-tab-mine"
            onClick={() => setMobPane('mine')}
          >
            {isRequester ? t('team.mobTabMineReq') : t('team.mobTabMineHelper')}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mobPane === 'peer'}
            className={mobPane === 'peer' ? 'on' : ''}
            data-testid="ra-mob-tab-peer"
            onClick={() => setMobPane('peer')}
          >
            {isRequester ? t('team.mobTabPeerReq') : t('team.mobTabPeerHelper')}
          </button>
        </div>
      </div>

      <div className={`ra-duo ${mobPane === 'mine' ? 'mob-mine' : 'mob-peer'}`}>
        <MySide
          binding={binding}
          codes={codes}
          rules={rules}
          onRulesSaved={onRulesSaved}
          pushTrouble={binding.push_trouble ?? ''}
          pushTroubleTransient={!!binding.push_trouble_transient}
        />
        {here || effectiveHealth === 'expired_or_invalid' ? (
          <PeerSide
            binding={binding}
            codes={codes}
            peer={peer}
            expired={effectiveHealth === 'expired_or_invalid'}
          />
        ) : (
          <PeerAway
            code={binding.code}
            onRefresh={() => void peer.reload({ force: true })}
          />
        )}
      </div>
    </div>
  );
}

/**
 * 首屏：双角色分流卡（「请人帮我操作」vs「帮对方操作」）。
 */
function Intro({
  onChanged,
}: {
  onChanged: () => void;
}) {
  const { t } = useTranslation();
  const [openExpanded, setOpenExpanded] = useState(false);
  const [rawCode, setRawCode] = useState('');
  const [joinLockedCode, setJoinLockedCode] = useState<string | null>(null);
  const [guideOpen, setGuideOpen] = useState(false);
  const toggleGuide = useCallback(() => setGuideOpen((v) => !v), []);

  const fgwMistake = isFgwInviteCode(rawCode);
  const cleanedCode = fgwMistake ? '' : cleanCode(rawCode);
  const codeFull = cleanedCode.length === CODE_LENGTH;

  return (
    <div className="ra-page" data-testid="ra-entry-page">
      <header className="ui-page-header">
        <div className="ui-page-header-titles">
          <h1 className="ui-page-header-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
            <ScreenShare size={15} strokeWidth={1.6} />
            {t('team.title')}
          </h1>
          <span className="ui-page-header-meta">{t('team.subtitle')}</span>
        </div>
        <div className="ui-page-header-actions">
          <button
            type="button"
            onClick={toggleGuide}
            aria-pressed={guideOpen}
            title={t('team.help')}
            aria-label={t('team.help')}
            data-testid="teams-help"
            className="page-header-btn page-header-btn--icon page-header-btn--ghost"
          >
            <HelpCircle size={14} />
          </button>
        </div>
      </header>

      {guideOpen ? <TeamsGuide onHide={toggleGuide} /> : null}

      <div className="ra-entry-scroll">
        <div className="ra-entry-wrap">
          <div className="ra-entry-hero">
            <h2>{t('team.entryTitle')}</h2>
            <p>{t('team.entrySubtitle')}</p>
          </div>

          <div className="ra-role-grid">
            {/* 左卡：请人帮我操作（被协助方） */}
            <section className="ra-role-card is-req-card" data-testid="ra-requester-card">
              <div className="ra-role-card-hd">
                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <span className="ra-role-ico is-req">
                    <HandHelping size={17} strokeWidth={1.6} />
                  </span>
                  <div>
                    <h3>{t('team.pathOpen')}</h3>
                  </div>
                </div>
                <span className="ra-role-badge is-requester">{t('team.roleRequesterBadge')}</span>
              </div>
              <p className="ra-role-desc">{t('team.pathOpenWhy')}</p>
              <div className="ra-role-foot">
                <button
                  type="button"
                  className="ra-btn-primary"
                  data-testid="ra-open-btn"
                  aria-pressed={openExpanded}
                  onClick={() => {
                    setOpenExpanded((v) => !v);
                    setJoinLockedCode(null);
                  }}
                >
                  <Plus size={14} strokeWidth={1.7} />
                  {t('team.generateCodeBtn')}
                </button>
              </div>
            </section>

            {/* 右卡：帮对方操作（协助方） */}
            <section className="ra-role-card" data-testid="ra-helper-card">
              <div className="ra-role-card-hd">
                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <span className="ra-role-ico is-help">
                    <Wrench size={17} strokeWidth={1.6} />
                  </span>
                  <div>
                    <h3>{t('team.pathJoin')}</h3>
                  </div>
                </div>
                <span className="ra-role-badge is-helper">{t('team.roleHelperBadge')}</span>
              </div>
              <p className="ra-role-desc">{t('team.pathJoinWhy')}</p>

              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  if (codeFull && !fgwMistake) {
                    setOpenExpanded(false);
                    setJoinLockedCode(cleanedCode);
                  }
                }}
                style={{ display: 'flex', flexDirection: 'column', gap: 10, marginTop: 'auto' }}
              >
                <input
                  type="text"
                  data-testid="ra-join-code-input"
                  className={`ra-code-input ${fgwMistake ? 'is-raw is-warn' : ''}`}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={t('team.codePlaceholder')}
                  value={fgwMistake ? rawCode : cleanedCode}
                  onChange={(e) => {
                    const nextVal = e.target.value;
                    if (isFgwInviteCode(nextVal) || nextVal.trim().toLowerCase().startsWith('fgw')) {
                      setRawCode(nextVal);
                    } else {
                      setRawCode(cleanCode(nextVal));
                    }
                  }}
                />

                {fgwMistake ? (
                  <div className="ra-inline-warn" data-testid="ra-fgw1-intercept" role="alert">
                    <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
                    <div style={{ flex: 1 }}>
                      <div>{t('team.fgwMistakeWarn')}</div>
                    </div>
                  </div>
                ) : !codeFull && cleanedCode.length > 0 ? (
                  <p className="text-xs text-text-muted">
                    {t('team.joinNeedFull')}（{cleanedCode.length}/{CODE_LENGTH}）
                  </p>
                ) : null}

                <div className="ra-role-foot">
                  <button
                    type="submit"
                    className="ra-btn-primary"
                    data-testid="ra-join-next-btn"
                    disabled={!codeFull || fgwMistake}
                  >
                    <Link2 size={14} strokeWidth={1.6} />
                    {t('team.connectAssistBtn')}
                  </button>
                </div>
              </form>
            </section>
          </div>

          {openExpanded ? (
            <div className="teams-path-body" data-testid="ra-open-panel">
              <StartTeamPanel onDone={onChanged} onCancel={() => setOpenExpanded(false)} />
            </div>
          ) : null}

          {joinLockedCode ? (
            <div className="teams-path-body" data-testid="ra-join-pick-panel">
              <JoinPick
                code={joinLockedCode}
                onDone={() => {
                  setJoinLockedCode(null);
                  onChanged();
                }}
                onBackToCode={() => setJoinLockedCode(null)}
              />
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}

/** 顶栏展开的「帮对方操作」快捷填码流（带 fgw1_ 误贴拦截）。 */
function JoinFlow({
  onDone,
  onCancel,
  joined,
  onGoTo,
}: {
  onDone: () => void;
  onCancel: () => void;
  joined: string[];
  onGoTo: (code: string) => void;
}) {
  const { t } = useTranslation();
  const [rawCode, setRawCode] = useState('');
  const [locked, setLocked] = useState<string | null>(null);

  const fgwMistake = isFgwInviteCode(rawCode);
  const code = fgwMistake ? '' : cleanCode(rawCode);
  const full = code.length === CODE_LENGTH;
  const already = full && joined.includes(code);

  if (locked) {
    return <JoinPick code={locked} onDone={onDone} onBackToCode={() => setLocked(null)} />;
  }

  return (
    <form
      className="teams-panel p-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (full && !already && !fgwMistake) setLocked(code);
      }}
    >
      <p className="teams-panel-title">{t('team.joinCodeTitle')}</p>
      <div className="mt-2 flex items-center gap-2">
        <input
          autoFocus
          data-testid="ra-bar-join-input"
          value={fgwMistake ? rawCode : code}
          onChange={(e) => {
            const v = e.target.value;
            if (isFgwInviteCode(v) || v.trim().toLowerCase().startsWith('fgw')) {
              setRawCode(v);
            } else {
              setRawCode(cleanCode(v));
            }
          }}
          placeholder={t('team.codePlaceholder')}
          aria-invalid={already || fgwMistake || undefined}
          className="w-60 rounded-md border border-border-color bg-bg-card px-2 py-1.5 font-mono text-sm tracking-widest"
        />
        <button
          type="submit"
          disabled={!full || already || fgwMistake}
          className="rounded-md bg-accent-primary px-3 py-1.5 text-xs text-[var(--text-on-accent)] disabled:opacity-40"
        >
          {t('team.joinNext')}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="px-2 py-1 text-xs text-text-muted hover:underline"
        >
          {t('team.cancel')}
        </button>
      </div>

      {fgwMistake ? (
        <div className="ra-inline-warn mt-2.5" data-testid="ra-fgw1-intercept" role="alert">
          <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
          <div style={{ flex: 1 }}>
            <div>{t('team.fgwMistakeWarn')}</div>
          </div>
        </div>
      ) : null}

      {!fgwMistake && !full && code.length > 0 && (
        <p className="mt-1.5 text-xs text-text-muted">
          {t('team.joinNeedFull')}（{code.length}/{CODE_LENGTH}）
        </p>
      )}

      {already && (
        <div className="mt-2.5 rounded-md border border-border-color bg-bg-subtle p-3">
          <p className="text-xs font-medium">{t('team.joinAlready')}</p>
          <p className="mt-1 text-[11px] leading-relaxed text-text-muted">
            {t('team.joinAlreadyWhy')}
          </p>
          <button
            type="button"
            onClick={() => onGoTo(code)}
            className="mt-2 text-[11px] text-accent-primary hover:underline"
          >
            {t('team.joinAlreadyGo')}
          </button>
        </div>
      )}
    </form>
  );
}

/** 第二步：拿 10 位协助码挑选己方协同会话进去。 */
function JoinPick({
  code,
  onDone,
  onBackToCode,
}: {
  code: string;
  onDone: () => void;
  onBackToCode: () => void;
}) {
  const { t } = useTranslation();
  const [trouble, setTrouble] = useState<TeamTrouble | null>(null);
  const [said, setSaid] = useState<string>('');
  const [waitSecs, setWaitSecs] = useState(0);

  useEffect(() => {
    if (trouble !== 'busy' || waitSecs <= 0) return;
    const timer = window.setTimeout(() => setWaitSecs((n) => n - 1), 1000);
    return () => window.clearTimeout(timer);
  }, [trouble, waitSecs]);

  const go = async (sessionId: string) => {
    setTrouble(null);
    try {
      await joinTeam(code, sessionId);
    } catch (err) {
      const kind = err instanceof TeamError ? err.trouble : 'relay_down';
      setTrouble(kind);
      setSaid(err instanceof Error ? err.message : String(err));
      if (kind === 'busy') setWaitSecs(RELAY_BUSY_WAIT_SECS);
      throw err;
    }
  };

  if (trouble) {
    return (
      <JoinTroubleCard
        trouble={trouble}
        said={said}
        waitSecs={waitSecs}
        onRetry={() => setTrouble(null)}
        onBackToCode={onBackToCode}
      />
    );
  }

  return (
    <StartTeamPanel
      title={t('team.joinPickTitle')}
      hint={t('team.joinPickHint')}
      confirmLabel={t('team.joinConfirm')}
      lastStepLabel={t('team.joinStepCode')}
      commit={go}
      onDone={onDone}
      onCancel={onBackToCode}
    />
  );
}

const RELAY_BUSY_WAIT_SECS = 10;

function JoinTroubleCard({
  trouble,
  said,
  waitSecs,
  onRetry,
  onBackToCode,
}: {
  trouble: TeamTrouble;
  said: string;
  waitSecs: number;
  onRetry: () => void;
  onBackToCode: () => void;
}) {
  const { t } = useTranslation();
  const copy = {
    bad_code: { title: t('team.joinBadCode'), why: t('team.joinBadCodeWhy') },
    relay_down: { title: t('team.joinRelayDown'), why: t('team.joinRelayDownWhy') },
    busy: { title: t('team.joinBusy'), why: t('team.joinBusyCount', { secs: waitSecs }) },
  }[trouble];

  const canRetry = trouble !== 'bad_code' && !(trouble === 'busy' && waitSecs > 0);

  return (
    <div className="teams-panel p-4">
      <p className="teams-panel-title text-accent-error">{copy.title}</p>
      <p className="teams-panel-hint">{copy.why}</p>
      {trouble === 'relay_down' && said && (
        <p className="mt-2 font-mono text-[11px] leading-relaxed text-text-dim">{said}</p>
      )}
      <div className="mt-3 flex items-center gap-2">
        {canRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-md bg-accent-primary px-3 py-1.5 text-xs text-[var(--text-on-accent)]"
          >
            {t('team.joinRetry')}
          </button>
        )}
        <button
          type="button"
          onClick={onBackToCode}
          className="px-2 py-1 text-xs text-text-muted hover:underline"
        >
          {t('team.joinBackToCode')}
        </button>
      </div>
    </div>
  );
}

/** 进行中顶部状态与断开控制栏。 */
function TeamBar({
  teams,
  binding,
  health,
  onSelect,
  onChanged,
  onLeaveStart,
  onLeaveFailed,
  guideOpen,
  onToggleGuide,
}: {
  teams: TeamBinding[];
  binding: TeamBinding;
  health: RelayLinkHealthState;
  onSelect: (code: string) => void;
  onChanged: () => void;
  onLeaveStart: () => void;
  onLeaveFailed: () => void;
  guideOpen: boolean;
  onToggleGuide: () => void;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [panel, setPanel] = useState<'open' | 'join' | null>(null);

  const leave = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    onLeaveStart();
    try {
      const reach = await leaveTeam(binding.code);
      if (reach === 'local-only') setNotice(t('team.leftLocalOnly'));
      onChanged();
    } catch (err) {
      onLeaveFailed();
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const done = () => {
    setPanel(null);
    onChanged();
  };

  const open = panel !== null;
  const btn = (pressed: boolean) => `page-header-btn ${pressed ? 'page-header-btn--pressed' : ''}`;
  const isRequester = binding.assist_role === 'requester';

  const healthMeta =
    health === 'expired_or_invalid'
      ? { cls: 'is-err', text: t('team.healthExpired') }
      : health === 'transient_retrying'
        ? { cls: 'is-retry', text: t('team.healthRetrying') }
        : { cls: 'is-ok', text: t('team.healthConnected') };

  return (
    <div
      className={
        open ? 'flex min-h-0 basis-2/3 flex-col overflow-y-auto overscroll-contain' : 'shrink-0'
      }
    >
      <header className="ui-page-header ra-ph">
        <div className="ui-page-header-titles">
          <h1
            className="ui-page-header-title"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          >
            <ScreenShare size={15} strokeWidth={1.6} />
            {t('team.title')}
          </h1>

          <div className="ra-ph-meta">
            <span
              className={`ra-role-badge ${isRequester ? 'is-requester' : 'is-helper'}`}
              data-testid="ra-role-badge"
            >
              {isRequester
                ? renderCompactLabel(t('team.roleActiveRequester'), t('team.roleActiveRequesterShort'))
                : renderCompactLabel(t('team.roleActiveHelper'), t('team.roleActiveHelperShort'))}
            </span>

            {teams.map((one) => (
              <CodeChip
                key={one.code}
                binding={one}
                selected={teams.length > 1 && one.code === binding.code}
                onSelect={() => onSelect(one.code)}
              />
            ))}

            <span className={`ra-health-pill ${healthMeta.cls}`} data-testid="ra-health-pill">
              <span className="ra-health-dot" />
              <span className="ra-hl-txt">{healthMeta.text}</span>
            </span>
          </div>
        </div>

        <div className="ui-page-header-actions">
          <button
            type="button"
            onClick={onToggleGuide}
            aria-pressed={guideOpen}
            title={t('team.help')}
            aria-label={t('team.help')}
            data-testid="teams-help"
            className={`${btn(guideOpen)} page-header-btn--icon page-header-btn--ghost`}
          >
            <HelpCircle size={14} />
          </button>
          <button
            type="button"
            onClick={() => setPanel(panel === 'open' ? null : 'open')}
            aria-pressed={panel === 'open'}
            title={t('team.openHint')}
            className={`${btn(panel === 'open')} page-header-btn--ghost ra-mob-hide`}
          >
            <Plus size={14} />
            <span className="ra-bar-txt">{t('team.open')}</span>
          </button>
          <button
            type="button"
            onClick={() => setPanel(panel === 'join' ? null : 'join')}
            aria-pressed={panel === 'join'}
            className={`${btn(panel === 'join')} page-header-btn--ghost ra-mob-hide`}
          >
            <Link2 size={14} />
            <span className="ra-bar-txt">{t('team.joinWithCode')}</span>
          </button>
          <button
            type="button"
            onClick={() => void leave()}
            disabled={busy}
            title={t('team.leaveHint')}
            data-testid="ra-disconnect-btn"
            className="ra-disconnect-btn"
          >
            <LogOut size={13} strokeWidth={1.7} />
            <span>{t('team.disconnectShort')}</span>
            <span className="ra-disc-extra">
              {t('team.disconnectBtn').replace(t('team.disconnectShort'), '')}
            </span>
          </button>
        </div>
      </header>

      {panel === 'open' && (
        <div className="teams-path-body border-b border-border-color px-4 py-3">
          <StartTeamPanel onDone={done} onCancel={() => setPanel(null)} />
        </div>
      )}
      {panel === 'join' && (
        <div className="teams-path-body border-b border-border-color px-4 py-3">
          <JoinFlow
            onDone={done}
            onCancel={() => setPanel(null)}
            joined={teams.map((one) => one.code)}
            onGoTo={(code) => {
              onSelect(code);
              setPanel(null);
            }}
          />
        </div>
      )}
      {error && <p className="px-4 py-2 text-xs text-accent-error">{error}</p>}
      {notice && <p className="px-4 py-2 text-xs text-text-muted">{notice}</p>}
    </div>
  );
}

/** 顶栏脱敏协助码胶囊：仅露前 4 位，一键复制完整码。 */
function CodeChip({
  binding,
  selected,
  onSelect,
}: {
  binding: TeamBinding;
  selected: boolean;
  onSelect: () => void;
}) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timer.current) window.clearTimeout(timer.current);
    },
    []
  );

  const copy = async () => {
    onSelect();
    const ok = await copyTextWithFallback(binding.code);
    setCopied(ok);
    if (timer.current) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setCopied(false), 2500);
  };

  return (
    <span
      data-testid="team-code-chip"
      className={`ra-code-pill ${selected ? 'is-sel' : ''}`}
    >
      <button type="button" onClick={onSelect} className="inline-flex items-center gap-1.5">
        <span>{t('team.codeLabel')}</span>
        <b data-testid="team-code">{maskCode(binding.code)}</b>
      </button>
      <button
        type="button"
        onClick={() => void copy()}
        aria-label={`${t('team.codeLabel')} — ${t('team.codeCopy')}`}
        data-testid="team-code-copy"
      >
        {copied ? <Check size={12} /> : <Copy size={12} />}
        {copied ? t('team.codeCopied') : t('team.codeCopy')}
      </button>
    </span>
  );
}

/** 左栏：我自己的本机会话现场 + 三档权限控制条 + 本地输入区。 */
function MySide({
  binding,
  codes,
  rules,
  onRulesSaved,
  pushTrouble,
  pushTroubleTransient,
}: {
  binding: TeamBinding;
  codes: string[];
  rules: RequestRules | null;
  onRulesSaved: (rules: RequestRules) => void;
  pushTrouble: string;
  pushTroubleTransient: boolean;
}) {
  const { t } = useTranslation();
  const sessionId = binding.session_id;
  const isRequester = binding.assist_role === 'requester';
  const sessions = useWorkbenchSessions();
  const mine = useWorkbenchRecords(sessionId, { live: true });
  const quoteSeq = useRef(0);
  const [quote, setQuote] = useState<{ text: string; at: number } | null>(null);

  const session = sessions.sessions.find((s) => s.session_id === sessionId) ?? null;
  const familyKey = session?.family ? FAMILY_LABEL_KEY[session.family] : undefined;
  const family = familyKey ? t(familyKey) : '';
  const records = useMemo(
    () => (mine.recordsSessionId === sessionId ? maskCodes(mine.records, codes) : []),
    [mine.records, mine.recordsSessionId, sessionId, codes]
  );
  const voice = useMemo(
    () => ({ user: t('team.voice.mineUser'), agent: t('team.voice.mineAgent') }),
    [t]
  );

  const override = useCallback(
    (record: WorkbenchRecord) => {
      const relayed = parseRelayed(record);
      if (!relayed) return null;
      return (
        <IncomingRequest
          body={relayed.body}
          code={binding.code}
          messageId={relayed.messageId}
          ts={record.ts}
          rules={rules}
        />
      );
    },
    [binding.code, rules]
  );

  const ledgerEntry = useSessionLedgerStore((state) => state.sessionsById[sessionId]);
  const wsConnected = useSessionLedgerStore((state) => state.wsConnected);
  const wsReconciling = useSessionLedgerStore((state) => state.wsReconciling);
  const reconcileOffline = useSessionLedgerStore((state) => state.reconcileOffline);
  const stableNoticeSelector = useMemo(() => createStableWorkbenchNoticeSelector(), []);
  const noticeDecision = stableNoticeSelector({
    entry: ledgerEntry,
    wsConnected,
    wsReconciling,
    reconcileOffline,
    effectiveBlockedByCard: false,
  });
  const queueCircuitBreakerReason =
    ledgerEntry?.queue.queueSuspended &&
    isQueueCircuitBreakerBlockReason(ledgerEntry?.queue.blockReason)
      ? ledgerEntry.queue.blockReason
      : null;
  const queueResuming = Boolean(
    ledgerEntry?.optimistic.some((it) => it.kind === 'queue_resume' && isIntentActive(it))
  );
  const teamNotice = useMemo(
    () =>
      resolveComposerNotice({
        decision: noticeDecision,
        branchNotice: null,
        t,
        onCheckStalled: () => {
          void checkStalledIntents(sessionId);
        },
        onDismissFailed: () => {
          useSessionLedgerStore.getState().dismissFailedIntent(sessionId);
        },
        queueCircuitBreakerReason,
        queueResuming,
        onResumeQueue: () => {
          void resumeSessionQueueCommand(sessionId);
        },
      }),
    [noticeDecision, t, sessionId, queueCircuitBreakerReason, queueResuming]
  );

  const cards = useDecisionCards({
    sessionId,
    records,
    blockedReason: null,
    directSubmit: true,
    onAnswerSubmitted: () => {
      void mine.reload();
      void sessions.reload();
    },
  });

  return (
    <section data-testid="teams-mine" className="me">
      <IdentityHeader
        who="me"
        title={isRequester ? t('team.you') : t('team.youHelper')}
        note={
          isRequester
            ? family
              ? t('team.youWho', { family })
              : t('team.youWhoPlain')
            : t('team.youHelperWho')
        }
      />

      {pushTrouble && pushTroubleTransient ? (
        <p role="status" className="px-4 pt-2 text-xs text-text-muted" title={pushTrouble}>
          {t('team.pushRetrying')}
        </p>
      ) : null}
      {pushTrouble && !pushTroubleTransient ? (
        <div
          role="alert"
          className="mx-3 mt-2 rounded-md bg-accent-error-10 px-3 py-2 text-xs leading-relaxed text-accent-error"
        >
          <span className="font-medium">{t('team.pushTroubleTitle')}</span>
          <span className="text-text-muted">{t('team.pushTroubleWhy')}</span>
          <div className="mt-1 break-all font-mono">{maskCodesIn(pushTrouble, codes)}</div>
        </div>
      ) : null}

      <div className="min-h-0 flex-1 overflow-auto">
        <RecordVoiceContext.Provider value={voice}>
          <RecordOverrideContext.Provider value={override}>
            <DecisionCardContext.Provider value={cards.host}>
              <RecordStream
                sessionId={sessionId}
                records={records}
                loading={mine.loading}
                loadingOlder={mine.loadingOlder}
                hasOlder={mine.hasOlder}
                error={mine.error}
                onLoadOlder={() => void mine.loadOlder()}
                awaitingAgent={mine.awaitingAgent}
                sessionRunning={session?.status === 'running' || mine.awaitingAgent}
                onQuote={(text) => setQuote({ text, at: (quoteSeq.current += 1) })}
              />
            </DecisionCardContext.Provider>
          </RecordOverrideContext.Provider>
        </RecordVoiceContext.Provider>
      </div>

      {isRequester && rules ? <MyRulesBar rules={rules} onSaved={onRulesSaved} /> : null}

      <div className="shrink-0 border-t border-border-color">
        <p className="flex min-w-0 items-center gap-[7px] whitespace-nowrap px-[14px] pt-2.5 text-[12px] font-semibold">
          <TeamAvatar who="me" size="sm" />
          {t('team.talkTitle')}
          <span className="min-w-0 truncate text-[11px] font-normal text-text-muted">
            {family ? t('team.talkWho', { family }) : t('team.talkWhoPlain')}
          </span>
        </p>
        <Composer
          sessionId={sessionId}
          family={session?.family ?? null}
          layout="embedded"
          running={session?.status === 'running' || mine.awaitingAgent}
          onSendStart={cards.onSendStart}
          onSendFailed={cards.onSendFailed}
          deliveredAt={mine.deliveredAt}
          outbound={mine.outbound}
          quote={quote}
          answer={cards.answer}
          notice={teamNotice}
          onSent={() => {
            void mine.reload();
            void sessions.reload();
          }}
        />
        <p
          data-testid="teams-leak-note"
          className="flex items-start gap-1.5 px-[14px] pb-2.5 text-[11px] leading-[1.45] text-text-muted"
        >
          <Eye size={13} className="mt-px shrink-0 text-accent-warning" />
          <span>{t('team.leakNote')}</span>
        </p>
      </div>
    </section>
  );
}

/** 对方还没连上时右栏等待态。 */
function PeerAway({ code, onRefresh }: { code: string; onRefresh: () => void }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    const ok = await copyTextWithFallback(code);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    }
  };

  return (
    <section className="peer">
      <IdentityHeader
        who="peer"
        title={t('team.peerHelper')}
        note={t('team.peerWho')}
        action={
          <button
            type="button"
            onClick={onRefresh}
            className="rounded-md p-1 text-text-muted hover:bg-bg-hover"
            title={t('team.refresh')}
          >
            <RefreshCw {...ICON} />
          </button>
        }
      />
      <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 px-8 text-center">
        <UserPlus size={22} strokeWidth={1.5} className="text-text-muted" />
        <p className="text-sm font-medium">{t('team.peerAwayTitle')}</p>
        <p className="max-w-xs text-xs leading-relaxed text-text-muted">{t('team.peerAwayWhy')}</p>
        <button
          type="button"
          className="ra-btn-secondary"
          data-testid="ra-away-copy-btn"
          onClick={() => void handleCopy()}
        >
          {copied ? <Check size={13} /> : <Copy size={13} />}
          {copied ? t('team.codeCopied') : `${t('team.codeCopy')} ${maskCode(code)}`}
        </button>
      </div>
    </section>
  );
}

const STALE_AFTER_MS = 10 * 60_000;
const PENDING_PREFIX = 'team-pending:';

/** 右栏：对方实时同屏现场 + 授权态横条 + 3 快捷场景胶囊 + 单一干净指令框。 */
function PeerSide({
  binding,
  codes,
  peer,
  expired,
}: {
  binding: TeamBinding;
  codes: string[];
  peer: ReturnType<typeof usePeerRecords>;
  expired: boolean;
}) {
  const { t } = useTranslation();
  const isHelper = binding.assist_role === 'helper';
  const silent = peer.records.length === 0;
  const [sent, setSent] = useState<SentRequest[]>([]);
  const sentSeq = useRef(0);
  const [now, setNow] = useState(() => Date.now());
  const [seen, setSeen] = useState<ReadonlySet<string>>(() => new Set());

  useEffect(() => {
    setSent([]);
    setSeen(new Set());
  }, [binding.code]);

  const waiting = sent.some((one) => !seen.has(one.key));
  useEffect(() => {
    if (!waiting) return;
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, [waiting]);

  const peerRules = peer.status?.peer_rules ?? null;
  const rules = peerRules ?? FRAGO_DEFAULT_RULES;
  const source: RulesSource = peerRules ? 'teammate' : 'frago';

  const records = useMemo(
    () => maskCodes(peer.records, codes).map((r) => ({ ...r, session_id: binding.code })),
    [peer.records, codes, binding.code]
  );

  const progress = useMemo(() => {
    const byRecord = new Map<string, { request: SentRequest; steps: RequestProgress['steps'] }>();
    const pending: { request: SentRequest; steps: RequestProgress['steps'] }[] = [];
    for (const request of sent) {
      const got = stepsFor(request, records);
      if (got.deliveredRecordId) byRecord.set(got.deliveredRecordId, { request, steps: got.steps });
      else if (!seen.has(request.key)) pending.push({ request, steps: got.steps });
    }
    return { byRecord, pending };
  }, [sent, records, seen]);

  useEffect(() => {
    const found = [...progress.byRecord.values()]
      .map(({ request }) => request.key)
      .filter((key) => !seen.has(key));
    if (found.length) setSeen((was) => new Set([...was, ...found]));
  }, [progress, seen]);

  const shown = useMemo(() => {
    if (!progress.pending.length) return records;
    const tail = progress.pending.map(({ request }, i): WorkbenchRecord => ({
      id: `${PENDING_PREFIX}${request.key}`,
      session_id: binding.code,
      group_id: null,
      seq: Number.MAX_SAFE_INTEGER - progress.pending.length + i,
      ts: request.sentAt,
      kind: 'user.say',
      agent_path: [],
      payload: { text: request.text },
      raw_available: false,
    }));
    return [...records, ...tail];
  }, [records, progress.pending, binding.code]);

  const footFor = (text: string, step: RequestStep, sentAt: number | null): string | null => {
    const guess = classifyTier(text);
    const tier = guess.tier === 'idle' ? 'read' : guess.tier;
    const verdict = verdictOf(tier, rules);
    if (step === 'sent' && sentAt !== null && now - sentAt > STALE_AFTER_MS) {
      return t('team.request.stale');
    }
    if (step === 'replied') return null;
    if (step === 'waiting_owner') return t('team.request.footWaiting');
    if (verdict === 'refuse') {
      return tier === 'never' ? t('team.request.footNever') : t('team.request.footRefuse');
    }
    return step === 'on_it' ? t('team.request.footOnIt') : null;
  };

  const override = useCallback(
    (record: WorkbenchRecord) => {
      if (record.id.startsWith(PENDING_PREFIX)) {
        const key = record.id.slice(PENDING_PREFIX.length);
        const hit = progress.pending.find((one) => one.request.key === key);
        if (!hit) return null;
        return (
          <RequestCard
            text={hit.request.text}
            steps={hit.steps}
            foot={footFor(hit.request.text, 'sent', hit.request.sentAt)}
          />
        );
      }
      const relayed = parseRelayed(record);
      if (!relayed) return null;
      const mineHit = progress.byRecord.get(record.id);
      const index = records.findIndex((one) => one.id === record.id);
      const steps = mineHit?.steps ?? stepsForRelayed(records, index, null);
      const current = steps[steps.length - 1].step;
      return (
        <RequestCard text={relayed.body} steps={steps} foot={footFor(relayed.body, current, null)} />
      );
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [progress, records, rules, now, t]
  );

  const voice = useMemo(
    () => ({ user: t('team.voice.peerUser'), agent: t('team.voice.peerAgent') }),
    [t]
  );

  const authBarMeta =
    rules.change === 'do'
      ? { cls: 'is-do', text: t('team.peerAuth.direct') }
      : rules.change === 'ask'
        ? { cls: 'is-ask', text: t('team.peerAuth.ask') }
        : { cls: 'is-refuse', text: t('team.peerAuth.refuse') };

  return (
    <section data-testid="teams-peer" className="peer">
      <IdentityHeader
        who="peer"
        title={isHelper ? t('team.peerHelper') : t('team.peerReq')}
        tag={t('team.readOnly')}
        note={silent ? t('team.peerSilent') : isHelper ? t('team.peerWho') : t('team.peerReqWho')}
        action={
          <button
            type="button"
            onClick={() => void peer.reload({ force: true })}
            className="rounded-md p-1 text-text-muted hover:bg-bg-hover"
            title={t('team.refresh')}
          >
            <RefreshCw {...ICON} />
          </button>
        }
      />

      <div
        className={`ra-peer-auth-bar ${authBarMeta.cls}`}
        data-testid="ra-peer-auth-bar"
        data-change={rules.change}
        data-source={source}
      >
        <div className="ra-peer-auth-l">
          <Shield size={13} strokeWidth={1.6} />
          <span>{authBarMeta.text}</span>
        </div>
        <span
          data-testid="peer-tiers-source"
          data-source={source}
          style={{ fontSize: 11, opacity: 0.85 }}
          title={source === 'teammate' ? t('team.tiers.byTeammateTip') : t('team.tiers.byFragoTip')}
        >
          {source === 'teammate' ? t('team.tiers.byTeammate') : t('team.tiers.byFrago')}
        </span>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        <RecordVoiceContext.Provider value={voice}>
          <RecordOverrideContext.Provider value={override}>
            <RecordStream
              sessionId={binding.code}
              records={shown}
              loading={peer.loading}
              loadingOlder={false}
              hasOlder={false}
              error={expired ? null : peer.error}
              onLoadOlder={() => {}}
            />
          </RecordOverrideContext.Provider>
        </RecordVoiceContext.Provider>
      </div>

      <Instruct
        code={binding.code}
        isHelper={isHelper}
        rules={rules}
        expired={expired}
        onSent={(text, messageId) => {
          sentSeq.current += 1;
          setSent((was) => [
            ...was,
            {
              key: String(sentSeq.current),
              text,
              sentAt: Date.now(),
              messageId: messageId || undefined,
            },
          ]);
          void peer.reload({ force: true });
        }}
      />
    </section>
  );
}

function IdentityHeader({
  who,
  title,
  tag,
  note,
  action,
}: {
  who: 'me' | 'peer';
  title: string;
  tag?: string;
  note?: string;
  action?: React.ReactNode;
}) {
  return (
    <header
      data-testid={`identity-${who}`}
      className="flex h-[52px] shrink-0 items-center gap-[9px] border-b border-border-color px-[14px]"
    >
      <TeamAvatar who={who} />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-[7px] text-[13px] font-semibold leading-[1.35]">
          {title}
          {tag ? (
            <span className="inline-flex h-[18px] items-center gap-1 rounded-full bg-[var(--peer-chip)] px-[7px] text-[11px] font-medium text-[var(--peer-ink)]">
              <Eye size={11} />
              {tag}
            </span>
          ) : null}
        </div>
        {note ? (
          <div className="truncate text-[11px] leading-[1.35] text-text-muted">{note}</div>
        ) : null}
      </div>
      {action}
    </header>
  );
}

/**
 * 右栏底部的指令输入区：
 * - 3 枚快捷场景填词胶囊（优化提示词 / 设计数字员工 / 排查当前报错），点击仅预填输入框绝不自动发送；
 * - 仅呈现单一干净指令输入框 + 实时权限预判提示 + 发送按钮（无重复 placeholder）。
 */
function Instruct({
  code,
  isHelper,
  rules,
  expired,
  onSent,
}: {
  code: string;
  isHelper: boolean;
  rules: RequestRules;
  expired: boolean;
  onSent: (text: string, messageId: string) => void;
}) {
  const { t } = useTranslation();
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const taRef = useRef<HTMLTextAreaElement | null>(null);
  const guess = useMemo(() => classifyTier(text), [text]);

  const fillScene = (sceneText: string) => {
    if (expired) return;
    setText(sceneText);
    taRef.current?.focus();
  };

  const submit = async () => {
    const body = text.trim();
    if (!body || busy || expired) return;
    setBusy(true);
    setError(null);
    try {
      const messageId = await sendToPeer(code, body);
      setText('');
      onSent(body, messageId);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      data-testid="teams-instruct"
      className="shrink-0 border-t border-border-color px-[14px] pb-3 pt-2.5"
    >
      <p className="flex min-w-0 items-center gap-[7px] whitespace-nowrap text-[12px] font-semibold">
        <TeamAvatar who="peer" size="sm" />
        {isHelper ? t('team.instructTitle') : t('team.instructTitleReq')}
        <span className="min-w-0 truncate text-[11px] font-normal text-text-muted">
          {t('team.instructWhen')}
        </span>
      </p>

      <div className="ra-scene-pills" data-testid="ra-scene-pills">
        <button
          type="button"
          className="ra-scene-pill"
          data-testid="ra-scene-prompt"
          disabled={expired}
          onClick={() => fillScene(t('team.scenePromptText'))}
        >
          <Sparkles size={12} strokeWidth={1.6} />
          {t('team.scenePromptLabel')}
        </button>
        <button
          type="button"
          className="ra-scene-pill"
          data-testid="ra-scene-employee"
          disabled={expired}
          onClick={() => fillScene(t('team.sceneEmployeeText'))}
        >
          <Bot size={12} strokeWidth={1.6} />
          {t('team.sceneEmployeeLabel')}
        </button>
        <button
          type="button"
          className="ra-scene-pill"
          data-testid="ra-scene-debug"
          disabled={expired}
          onClick={() => fillScene(t('team.sceneDebugText'))}
        >
          <Bug size={12} strokeWidth={1.6} />
          {t('team.sceneDebugLabel')}
        </button>
      </div>

      <div className="mt-[8px] rounded-lg border border-border-color bg-bg-primary px-2.5 py-2">
        <textarea
          ref={taRef}
          data-testid="ra-instruct-input"
          value={text}
          disabled={expired || busy}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) void submit();
          }}
          rows={2}
          placeholder={
            expired ? t('team.instructPlaceholderExpired') : t('team.instructPlaceholder')
          }
          className="block w-full resize-none border-0 bg-transparent text-[13px] leading-[1.5] text-text-primary outline-none placeholder:text-text-muted disabled:opacity-50"
        />
        <div
          className={`mt-1.5 flex items-center gap-2.5 ${guess.tier === 'idle' ? 'justify-end' : ''}`}
        >
          {guess.tier !== 'idle' ? <Prediction guess={guess} rules={rules} /> : null}
          <button
            type="button"
            onClick={() => void submit()}
            disabled={expired || busy || !text.trim()}
            data-testid="teams-instruct-send"
            className="page-header-btn shrink-0 self-end"
          >
            <Send size={13} />
            {t('team.instructSend')}
          </button>
        </div>
      </div>

      {error ? (
        <p className="mt-1.5 text-xs text-accent-error">{maskCodesIn(error, [code])}</p>
      ) : null}
    </div>
  );
}
