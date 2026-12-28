/**
 * WhisperPage — 「好友」（Friends · `#/friends`，兼容 `#/whisper`）主页面容器。
 *
 * 严格遵循放行单 `PM-RELEASE-20261228-SOCIAL-ASSIST-1` 与视觉交接规范：
 * - 物理独立于 `vibeTeaming/**`（远程协助）；
 * - 生产代码零原型演示横条（无 `wh-demo-bar`）；
 * - 所有好友/名片/策略/消息经前端轻本体白名单投影，绝不形成双真源；
 * - 复用 `GitHubSetupModal` 必传 `skipDataRepoAutoInit={true}` 防止与数据仓库初始化串线；
 * - 一次性 `fgw1_` 好友邀请码仅存非持久化内存 `Map`，刷新或离开 `awaiting_handshake` 立即清除；
 * - 低权默认：界面不提供 `change="allow"` 选项，存在历史遗留高危配置时顶部亮起一键修复横幅。
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  ArrowRight,
  Check,
  Link2,
  Plus,
  Users,
  X,
} from 'lucide-react';
import * as api from '@/api';
import type { GhCliStatus } from '@/types/api';
import { usePageStore } from '@/stores/pageStore';
import { useUIStore } from '@/stores/uiStore';
import { useWorkbenchSessions } from '@/hooks/useWorkbenchSessions';
import { useEmployeeList } from '@/hooks/useEmployees';
import { useWhisper, type FriendAdoptGuidancePayload } from '@/hooks/useWhisper';
import {
  isWhisperTerminalState,
  type WhisperChannelProjection,
  type WhisperGuidanceTopic,
  type WhisperMessageProjection,
  type WhisperPolicyRead,
  type WhisperUiPolicyChange,
} from '@/ontology/readonlyProjection';
import GitHubSetupModal from '@/components/github/GitHubSetupModal';
import WhisperHeader from './WhisperHeader';
import WhisperAuthGate from './WhisperAuthGate';
import WhisperChannelRail from './WhisperChannelRail';
import FriendAddView from './FriendAddView';
import FriendProfileModal from './FriendProfileModal';
import FriendMetaModal from './FriendMetaModal';
import AdoptGuidanceModal, { type AdoptGuidanceDraft } from './AdoptGuidanceModal';
import QuoteSnippetModal, { type AttachedSessionQuote } from './QuoteSnippetModal';
import WhisperInviteCard from './WhisperInviteCard';
import WhisperConfirmCard from './WhisperConfirmCard';
import WhisperWaitingCard from './WhisperWaitingCard';
import WhisperChatPane, { type AdoptedReceiptInfo } from './WhisperChatPane';
import WhisperCloseModal from './WhisperCloseModal';
import {
  getFriendDisplayName,
  resolveWhisperErrorText,
  sortActiveChannels,
  sortArchiveChannels,
} from './whisperUtils';

type SubView = 'detail' | 'add-friend';

export interface WhisperPageProps {
  /** 由 PageHost / OsV2Shell 显式透传当前活跃态，缺省回退 currentPage 判断以兼容单测。 */
  isActive?: boolean;
}

export default function WhisperPage({ isActive }: WhisperPageProps = {}) {
  const { t } = useTranslation();
  const currentPage = usePageStore((s) => s.currentPage);
  const currentWhisperChannelId = usePageStore((s) => s.currentWhisperChannelId);
  const setCurrentWhisperChannelId = usePageStore((s) => s.setCurrentWhisperChannelId);
  const switchPage = usePageStore((s) => s.switchPage);
  const showToast = useUIStore((s) => s.showToast);

  const isActivePage = isActive ?? currentPage === 'whisper';

  const [helpOpen, setHelpOpen] = useState(false);
  const [forceAuthGate, setForceAuthGate] = useState(false);
  const [readOnlyBrowse, setReadOnlyBrowse] = useState(false);
  const [subView, setSubView] = useState<SubView>('detail');
  const [addInitialTab, setAddInitialTab] = useState<'share' | 'enter'>('share');
  const [archiveOpen, setArchiveOpen] = useState(false);
  const [mobileView, setMobileView] = useState<'list' | 'detail'>('detail');
  const [closeModalChannelId, setCloseModalChannelId] = useState<string | null>(null);

  const [draftsByChannel, setDraftsByChannel] = useState<Record<string, string>>({});
  const [composeModeByChannel, setComposeModeByChannel] = useState<
    Record<string, 'chat' | 'agent_guidance'>
  >({});
  const [guidanceTopicByChannel, setGuidanceTopicByChannel] = useState<
    Record<string, WhisperGuidanceTopic>
  >({});
  const [attachedQuoteByChannel, setAttachedQuoteByChannel] = useState<
    Record<string, AttachedSessionQuote | null>
  >({});

  // 好友扩展交互弹层
  const [myCardModalOpen, setMyCardModalOpen] = useState(false);
  const [editMetaChannelId, setEditMetaChannelId] = useState<string | null>(null);
  const [adoptDraft, setAdoptDraft] = useState<AdoptGuidanceDraft | null>(null);
  const [quoteModalChannelId, setQuoteModalChannelId] = useState<string | null>(null);
  const [adoptedReceipts, setAdoptedReceipts] = useState<Record<string, AdoptedReceiptInfo>>({});
  const [adoptToast, setAdoptToast] = useState<{
    targetName: string;
    sessionId: string | null;
    targetType: 'session' | 'employee';
  } | null>(null);

  // 复用 GitHubSetupModal（防串线：必传 skipDataRepoAutoInit={true}）
  const [ghModalOpen, setGhModalOpen] = useState(false);
  const [ghStatus, setGhStatus] = useState<GhCliStatus | null>(null);

  const handleAutoActivated = useCallback(
    (ch: WhisperChannelProjection) => {
      const peer = ch.peer_login || ch.expected_peer || 'peer';
      showToast(
        ch.role === 'creator'
          ? t('whisper.toast.creatorAutoActivated', { peer })
          : t('whisper.toast.acceptorActivated', { peer }),
        'success'
      );
    },
    [showToast, t]
  );

  const whisper = useWhisper({
    isActivePage,
    selectedChannelId: currentWhisperChannelId,
    onChannelAutoActivated: handleAutoActivated,
  });

  const { sessions: workbenchSessions } = useWorkbenchSessions();
  const { employees } = useEmployeeList(isActivePage);

  const sessionTitleById = useMemo(() => {
    const map = new Map<string, string>();
    for (const s of workbenchSessions) {
      if (s.session_id) map.set(s.session_id, s.title);
    }
    return map;
  }, [workbenchSessions]);

  const activeSorted = useMemo(() => sortActiveChannels(whisper.channels), [whisper.channels]);
  const archiveSorted = useMemo(() => sortArchiveChannels(whisper.channels), [whisper.channels]);

  useEffect(() => {
    if (whisper.loading || whisper.channels.length === 0) return;
    if (
      currentWhisperChannelId &&
      whisper.channels.some((c) => c.channel_id === currentWhisperChannelId)
    ) {
      const cur = whisper.channels.find((c) => c.channel_id === currentWhisperChannelId);
      if (cur && isWhisperTerminalState(cur.local_state) && !archiveOpen) {
        setArchiveOpen(true);
      }
      return;
    }
    const fallback = activeSorted[0] ?? archiveSorted[0] ?? null;
    if (fallback && subView === 'detail') {
      setCurrentWhisperChannelId(fallback.channel_id);
    }
  }, [
    whisper.loading,
    whisper.channels,
    currentWhisperChannelId,
    activeSorted,
    archiveSorted,
    archiveOpen,
    subView,
    setCurrentWhisperChannelId,
  ]);

  useEffect(() => {
    if (whisper.authReady && readOnlyBrowse) {
      setReadOnlyBrowse(false);
    }
  }, [whisper.authReady, readOnlyBrowse]);

  useEffect(() => {
    if (!adoptToast) return;
    const timer = window.setTimeout(() => setAdoptToast(null), 8000);
    return () => window.clearTimeout(timer);
  }, [adoptToast]);

  const showAuthGate =
    !whisper.loading && (forceAuthGate || (!whisper.authReady && !readOnlyBrowse));
  const isEmptyState =
    !showAuthGate &&
    !whisper.loading &&
    whisper.channels.length === 0 &&
    subView === 'detail';
  const isDualPane = !showAuthGate && !isEmptyState;

  const selectedChannel =
    whisper.selectedChannel ?? activeSorted[0] ?? archiveSorted[0] ?? null;

  // ── 凭证交互 ─────────────────────────────────────────────────────────────

  const handleOpenGhModal = useCallback(async () => {
    setGhModalOpen(true);
    try {
      const st = await api.checkGhCli(false);
      setGhStatus(st);
    } catch {
      setGhStatus({ installed: false, authenticated: false });
    }
  }, []);

  const handleGhModalStatusChange = useCallback(async () => {
    await whisper.loadState({ verifyAuth: false });
    const check = await whisper.runAuthCheck();
    if (check?.ok) {
      setForceAuthGate(false);
      setReadOnlyBrowse(false);
      setGhModalOpen(false);
      showToast(t('whisper.toast.ghConnected', { login: check.login }), 'success');
    }
  }, [whisper, showToast, t]);

  const handleRecheckAuth = useCallback(async () => {
    const check = await whisper.runAuthCheck();
    if (check?.ok) {
      showToast(t('whisper.toast.authVerified', { login: check.login }), 'success');
    } else if (check && check.has_gist_scope === false) {
      showToast(t('whisper.gate.warnMissingGistTitle'), 'warning');
    } else {
      showToast(t('whisper.errors.authInvalid'), 'error');
    }
  }, [whisper, showToast, t]);

  const handleSavePat = useCallback(
    async (token: string) => {
      const res = await whisper.saveToken(token);
      setForceAuthGate(false);
      setReadOnlyBrowse(false);
      showToast(
        t('whisper.toast.patSaved', { login: res.check.login || 'GitHub' }),
        'success'
      );
    },
    [whisper, showToast, t]
  );

  const handleClearLocalToken = useCallback(async () => {
    try {
      const res = await whisper.clearToken();
      if (res.status.configured) {
        const remainingSource = res.env_still_active
          ? t('whisper.auth.sourceEnv')
          : t('whisper.auth.sourceGh');
        showToast(
          t('whisper.toast.localTokenClearedStillActive', { source: remainingSource }),
          'info'
        );
      } else {
        setForceAuthGate(false);
        setReadOnlyBrowse(false);
        showToast(t('whisper.toast.localTokenCleared'), 'info');
      }
    } catch (err) {
      showToast(resolveWhisperErrorText(err, t), 'error');
    }
  }, [whisper, showToast, t]);

  // ── 策略、名片、好友备注与采纳操作 ────────────────────────────────────────

  const handleChangePolicy = useCallback(
    async (patch: { read?: WhisperPolicyRead; change?: WhisperUiPolicyChange }) => {
      try {
        await whisper.updatePolicy(patch);
        showToast(t('whisper.toast.policySaved'), 'success');
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleFixLegacyUnsafe = useCallback(async () => {
    try {
      await whisper.fixLegacyUnsafeChange();
      showToast(t('whisper.toast.legacyFixed'), 'success');
    } catch (err) {
      showToast(resolveWhisperErrorText(err, t), 'error');
    }
  }, [whisper, showToast, t]);

  const handleSaveMyProfile = useCallback(
    async (payload: { display_name: string; specialties: string[]; bio: string }) => {
      try {
        await whisper.saveMyProfile(payload);
        setMyCardModalOpen(false);
        showToast(t('whisper.toast.profileSaved'), 'success');
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleSaveAndSendProfile = useCallback(
    async (payload: { display_name: string; specialties: string[]; bio: string }) => {
      try {
        await whisper.saveMyProfile(payload);
        if (selectedChannel && selectedChannel.local_state === 'active') {
          await whisper.sendProfileCard(selectedChannel.channel_id);
          showToast(t('whisper.toast.profileSent'), 'success');
        } else {
          showToast(t('whisper.toast.profileSaved'), 'success');
        }
        setMyCardModalOpen(false);
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, selectedChannel, showToast, t]
  );

  const handleSendProfileCardDirect = useCallback(
    async (channelId: string) => {
      try {
        await whisper.sendProfileCard(channelId);
        showToast(t('whisper.toast.profileSent'), 'success');
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleSaveFriendMeta = useCallback(
    async (
      channelId: string,
      payload: { friend_alias: string; friend_tags: string[]; friend_note: string }
    ) => {
      try {
        await whisper.saveChannelMeta(channelId, payload);
        setEditMetaChannelId(null);
        showToast(t('whisper.toast.friendMetaSaved'), 'success');
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleChangeBoundSession = useCallback(
    async (channelId: string, sessionId: string) => {
      try {
        await whisper.saveChannelMeta(channelId, { session_id: sessionId });
        showToast(t('whisper.toast.policySaved'), 'success');
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleAdoptSubmit = useCallback(
    async (
      channelId: string,
      payload: FriendAdoptGuidancePayload,
      targetDisplayName: string
    ) => {
      const res = await whisper.adoptGuidance(channelId, payload);
      const resolvedSessionId = res.session_id || payload.session_id || null;
      if (adoptDraft) {
        const key = `${adoptDraft.channelId}:inbound:${adoptDraft.msgSeq}`;
        setAdoptedReceipts((prev) => ({
          ...prev,
          [key]: {
            targetName: targetDisplayName,
            sessionId: resolvedSessionId,
          },
        }));
      }
      setAdoptDraft(null);
      showToast(t('whisper.adopt.adoptedToast', { target: targetDisplayName }), 'success');
      setAdoptToast({
        targetName: targetDisplayName,
        sessionId: resolvedSessionId,
        targetType: payload.target_type,
      });
    },
    [whisper, adoptDraft, showToast, t]
  );

  // ── 添加好友与会话交互 ───────────────────────────────────────────────────

  const handleOpenChannelSubmit = useCallback(
    async (params: { session_id: string; expected_peer: string; ttl_seconds: number }) => {
      const res = await whisper.openChannel(params);
      setCurrentWhisperChannelId(res.channel.channel_id);
      setSubView('detail');
      setMobileView('detail');
      showToast(t('whisper.toast.inviteGenerated'), 'success');
    },
    [whisper, setCurrentWhisperChannelId, showToast, t]
  );

  const handleJoinChannelSubmit = useCallback(
    async (inviteToken: string, sessionId: string) => {
      const res = await whisper.joinChannel(inviteToken, sessionId);
      setCurrentWhisperChannelId(res.channel.channel_id);
      setSubView('detail');
      setMobileView('detail');
      showToast(t('whisper.toast.joinReplySent'), 'success');
    },
    [whisper, setCurrentWhisperChannelId, showToast, t]
  );

  const handleSelectChannel = useCallback(
    (channelId: string) => {
      setSubView('detail');
      setCurrentWhisperChannelId(channelId);
      setMobileView('detail');
    },
    [setCurrentWhisperChannelId]
  );

  const handleConfirm = useCallback(
    async (channelId: string) => {
      try {
        const ch = await whisper.confirmChannel(channelId);
        showToast(t('whisper.toast.confirmed', { peer: ch.peer_login || 'peer' }), 'success');
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleReject = useCallback(
    async (channelId: string) => {
      try {
        await whisper.rejectChannel(channelId);
        setArchiveOpen(true);
        showToast(t('whisper.toast.rejected'), 'info');
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleSyncWaiting = useCallback(
    async (channelId: string) => {
      try {
        const res = await whisper.syncChannel(channelId);
        if (res.outcome.activated || res.channel.local_state === 'active') {
          showToast(
            t('whisper.toast.acceptorActivated', {
              peer: res.channel.peer_login || 'peer',
            }),
            'success'
          );
        } else if (res.outcome.rejected_unauthorized > 0) {
          showToast(
            t('whisper.toast.hijackDetected', { n: res.outcome.rejected_unauthorized }),
            'warning'
          );
        } else if (res.channel.local_state === 'awaiting_confirmation') {
          showToast(
            t('whisper.toast.peerRepliedNeedConfirm', {
              peer: res.channel.peer_login || 'peer',
            }),
            'info'
          );
        } else {
          showToast(t('whisper.toast.syncStillWaiting'), 'info');
        }
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleCheckNew = useCallback(
    async (channelId: string) => {
      try {
        const res = await whisper.checkChannel(channelId);
        const { received, swept_acked_frames, not_modified } = res.report;
        if (received > 0 && swept_acked_frames > 0) {
          showToast(
            t('whisper.toast.checkReceivedAndCleared', {
              received,
              cleared: swept_acked_frames,
            }),
            'success'
          );
        } else if (received > 0) {
          showToast(t('whisper.toast.checkReceivedOnly', { received }), 'success');
        } else if (swept_acked_frames > 0) {
          showToast(t('whisper.toast.checkClearedOnly', { cleared: swept_acked_frames }), 'success');
        } else if (not_modified) {
          showToast(t('whisper.toast.checkNoNewNotModified'), 'info');
        } else {
          showToast(t('whisper.toast.checkNoNew'), 'info');
        }
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [whisper, showToast, t]
  );

  const handleSend = useCallback(
    async (channelId: string) => {
      const rawDraft = (draftsByChannel[channelId] ?? '').trim();
      const quote = attachedQuoteByChannel[channelId] ?? null;
      if (!rawDraft && !quote) return;

      const mode = composeModeByChannel[channelId] ?? 'chat';
      const topic = guidanceTopicByChannel[channelId] ?? 'prompt';
      const combinedText = quote
        ? `[${t('whisper.quote.slotHeader')} · ${quote.session_title}]\n${quote.text}${rawDraft ? `\n\n${rawDraft}` : ''}`
        : rawDraft;

      try {
        await whisper.sendMessage(channelId, combinedText, {
          messageKind: mode,
          guidanceTopic: mode === 'agent_guidance' ? topic : '',
        });
        setDraftsByChannel((prev) => ({ ...prev, [channelId]: '' }));
        if (quote) {
          setAttachedQuoteByChannel((prev) => ({ ...prev, [channelId]: null }));
        }
      } catch (err) {
        showToast(resolveWhisperErrorText(err, t), 'error');
      }
    },
    [
      draftsByChannel,
      attachedQuoteByChannel,
      composeModeByChannel,
      guidanceTopicByChannel,
      whisper,
      showToast,
      t,
    ]
  );

  const handleConfirmClose = useCallback(async () => {
    if (!closeModalChannelId) return;
    const targetId = closeModalChannelId;
    try {
      await whisper.closeChannel(targetId);
      setCloseModalChannelId(null);
      setArchiveOpen(true);
      showToast(t('whisper.toast.closedDestroyed'), 'success');
    } catch (err) {
      showToast(resolveWhisperErrorText(err, t), 'error');
    }
  }, [closeModalChannelId, whisper, showToast, t]);

  const closeModalChannel = closeModalChannelId
    ? whisper.channels.find((c) => c.channel_id === closeModalChannelId) ?? null
    : null;
  const editMetaChannel = editMetaChannelId
    ? whisper.channels.find((c) => c.channel_id === editMetaChannelId) ?? null
    : null;

  const openAddFriend = (tab: 'share' | 'enter') => {
    setAddInitialTab(tab);
    setSubView('add-friend');
    setMobileView('detail');
  };

  const renderEmptyState = () => (
    <div className="wh-center-scroll" data-testid="wh-empty-state">
      <div className="wh-empty-wrap">
        <div className="wh-empty-hd">
          <div className="wh-empty-ico">
            <Users size={19} strokeWidth={1.6} />
          </div>
          <h2>{t('whisper.empty.title')}</h2>
          <p>{t('whisper.empty.subtitle')}</p>
        </div>
        <div className="wh-entry-grid">
          <button
            type="button"
            className="wh-entry-card is-primary-entry"
            data-testid="wh-empty-open-card"
            onClick={() => openAddFriend('share')}
          >
            <span className="wh-entry-ico">
              <Plus size={16} strokeWidth={1.7} />
            </span>
            <h3>{t('whisper.empty.openTitle')}</h3>
            <p>{t('whisper.empty.openDesc')}</p>
            <span className="wh-entry-cta">
              {t('whisper.empty.openCta')}
              <ArrowRight size={13} strokeWidth={1.7} />
            </span>
          </button>

          <button
            type="button"
            className="wh-entry-card"
            data-testid="wh-empty-join-card"
            onClick={() => openAddFriend('enter')}
          >
            <span className="wh-entry-ico">
              <Link2 size={16} strokeWidth={1.6} />
            </span>
            <h3>{t('whisper.empty.joinTitle')}</h3>
            <p>{t('whisper.empty.joinDesc')}</p>
            <span className="wh-entry-cta">
              {t('whisper.empty.joinCta')}
              <ArrowRight size={13} strokeWidth={1.7} />
            </span>
          </button>
        </div>

        <div className="wh-compare-note">{t('whisper.help.compareBody')}</div>
      </div>
    </div>
  );

  const renderRightPane = () => {
    if (subView === 'add-friend') {
      return (
        <FriendAddView
          initialTab={addInitialTab}
          openBusy={whisper.busyAction === 'open'}
          joinBusy={whisper.busyAction === 'join'}
          onCancel={() => setSubView('detail')}
          onGoToAssist={() => switchPage('vibe_teaming')}
          onSubmitOpen={handleOpenChannelSubmit}
          onSubmitJoin={handleJoinChannelSubmit}
        />
      );
    }
    if (!selectedChannel) {
      return renderEmptyState();
    }

    const cid = selectedChannel.channel_id;
    if (selectedChannel.local_state === 'awaiting_handshake') {
      return (
        <WhisperInviteCard
          channel={selectedChannel}
          inviteToken={whisper.inviteTokens.get(cid) ?? null}
          securityAlerts={whisper.alertsByChannel[cid] ?? []}
          syncing={whisper.busyAction === `sync:${cid}`}
          rejecting={whisper.busyAction === `reject:${cid}`}
          onCopied={() => showToast(t('whisper.toast.inviteCopied'), 'success')}
          onRefresh={() => void handleSyncWaiting(cid)}
          onCancelAndRevoke={() => void handleReject(cid)}
        />
      );
    }
    if (selectedChannel.local_state === 'awaiting_confirmation') {
      return (
        <WhisperConfirmCard
          channel={selectedChannel}
          confirming={whisper.busyAction === `confirm:${cid}`}
          rejecting={whisper.busyAction === `reject:${cid}`}
          onConfirm={() => void handleConfirm(cid)}
          onReject={() => void handleReject(cid)}
        />
      );
    }
    if (selectedChannel.local_state === 'pending_activation') {
      return (
        <WhisperWaitingCard
          channel={selectedChannel}
          syncing={whisper.busyAction === `sync:${cid}`}
          onCopiedSas={() => showToast(t('whisper.toast.sasCopied'), 'success')}
          onCheckConnection={() => void handleSyncWaiting(cid)}
        />
      );
    }

    return (
      <WhisperChatPane
        channel={selectedChannel}
        messages={whisper.messagesByChannel[cid] ?? []}
        messagesLoading={whisper.messagesLoading}
        policy={whisper.policy}
        sessions={workbenchSessions}
        boundSessionTitle={
          selectedChannel.session_id ? sessionTitleById.get(selectedChannel.session_id) ?? null : null
        }
        draft={draftsByChannel[cid] ?? ''}
        composeMode={composeModeByChannel[cid] ?? 'chat'}
        guidanceTopic={guidanceTopicByChannel[cid] ?? 'prompt'}
        attachedQuote={attachedQuoteByChannel[cid] ?? null}
        adoptedReceipts={adoptedReceipts}
        sending={whisper.busyAction === `send:${cid}`}
        sendingProfile={whisper.busyAction === `send_profile:${cid}`}
        checking={whisper.busyAction === `check:${cid}`}
        savingPolicy={whisper.policySaving}
        savingSession={whisper.busyAction === `meta:${cid}`}
        readOnlyMode={!whisper.authReady}
        gapDismissed={Boolean(whisper.dismissedGapIds[cid])}
        onChangeDraft={(val) =>
          setDraftsByChannel((prev) => ({
            ...prev,
            [cid]: val,
          }))
        }
        onChangeComposeMode={(mode) =>
          setComposeModeByChannel((prev) => ({
            ...prev,
            [cid]: mode,
          }))
        }
        onChangeGuidanceTopic={(topic) =>
          setGuidanceTopicByChannel((prev) => ({
            ...prev,
            [cid]: topic,
          }))
        }
        onOpenQuoteModal={() => setQuoteModalChannelId(cid)}
        onClearAttachedQuote={() =>
          setAttachedQuoteByChannel((prev) => ({
            ...prev,
            [cid]: null,
          }))
        }
        onSend={() => void handleSend(cid)}
        onSendProfileCard={() => void handleSendProfileCardDirect(cid)}
        onCheckNew={() => void handleCheckNew(cid)}
        onEditFriend={() => setEditMetaChannelId(cid)}
        onAdoptMessage={(msg: WhisperMessageProjection) =>
          setAdoptDraft({
            channelId: cid,
            msgSeq: msg.seq,
            fromName: getFriendDisplayName(selectedChannel, t),
            initialText: msg.text,
          })
        }
        onCopiedText={() => showToast(t('whisper.toast.copiedText'), 'success')}
        onRequestCloseModal={() => setCloseModalChannelId(cid)}
        onDismissGap={() => whisper.dismissGapWarning(cid)}
        onOpenBoundSession={(sid) => switchPage('session_workbench', sid)}
        onChangePolicy={(patch) => void handleChangePolicy(patch)}
        onChangeBoundSession={(sid) => void handleChangeBoundSession(cid, sid)}
        onGoToAssist={() => switchPage('vibe_teaming')}
      />
    );
  };

  return (
    <div className="wh-page" data-testid="whisper-page">
      <WhisperHeader
        authReady={whisper.authReady}
        authStatus={whisper.authStatus}
        authCheck={whisper.authCheck}
        authChecking={whisper.authChecking}
        myProfile={whisper.myProfile}
        showMobileBack={isDualPane && mobileView === 'detail'}
        helpOpen={helpOpen}
        onMobileBack={() => setMobileView('list')}
        onOpenMyCard={() => setMyCardModalOpen(true)}
        onToggleHelp={() => setHelpOpen((v) => !v)}
        onRecheckAuth={() => void handleRecheckAuth()}
        onOpenPatGate={() => {
          setForceAuthGate(true);
          setReadOnlyBrowse(false);
        }}
        onClearLocalToken={() => void handleClearLocalToken()}
        clearingToken={whisper.busyAction === 'clear_token'}
      />

      {!showAuthGate && !whisper.loading && whisper.legacyUnsafeChange ? (
        <div className="fr-legacy-warn-bar" data-testid="fr-legacy-allow-banner" role="alert">
          <div className="fr-legacy-warn-l">
            <AlertTriangle size={15} strokeWidth={1.6} />
            <span>{t('whisper.policy.legacyWarnText')}</span>
          </div>
          <button
            type="button"
            className="fr-legacy-fix-btn"
            data-testid="fr-legacy-fix-btn"
            disabled={whisper.policySaving}
            onClick={() => void handleFixLegacyUnsafe()}
          >
            {t('whisper.policy.legacyFixBtn')}
          </button>
        </div>
      ) : null}

      {whisper.loading ? (
        <div className="wh-center-scroll">
          <div className="wh-empty-msg">{t('whisper.common.loading')}</div>
        </div>
      ) : showAuthGate ? (
        <WhisperAuthGate
          authIssue={whisper.authIssue}
          authErrorDetail={whisper.authErrorDetail}
          localChannelCount={whisper.channels.length}
          saving={whisper.busyAction === 'save_token'}
          canReturnToWorkspace={whisper.authReady && forceAuthGate}
          onOpenGhModal={() => void handleOpenGhModal()}
          onSavePat={handleSavePat}
          onViewReadOnlyHistory={() => {
            setForceAuthGate(false);
            setReadOnlyBrowse(true);
            setArchiveOpen(true);
            setSubView('detail');
          }}
          onReturnToWorkspace={() => setForceAuthGate(false)}
        />
      ) : isEmptyState ? (
        renderEmptyState()
      ) : (
        <div
          className={`wh-shell ${mobileView === 'list' ? 'mob-list' : 'mob-detail'}`}
          data-testid="wh-shell"
        >
          <WhisperChannelRail
            channels={whisper.channels}
            selectedChannelId={selectedChannel?.channel_id ?? null}
            subView={subView}
            archiveOpen={archiveOpen}
            readOnlyMode={!whisper.authReady}
            onToggleArchive={() => setArchiveOpen((v) => !v)}
            onSelectChannel={handleSelectChannel}
            onOpenAddFriend={() => openAddFriend('share')}
          />
          <section className="wh-main" data-testid="wh-main-pane">
            {renderRightPane()}
          </section>
        </div>
      )}

      {adoptToast ? (
        <div className="fr-adopt-toast" data-testid="fr-adopt-toast" role="status">
          <Check size={14} strokeWidth={1.8} style={{ color: 'var(--accent-primary)', flexShrink: 0 }} />
          <span>{t('whisper.adopt.adoptedToast', { target: adoptToast.targetName })}</span>
          <button
            type="button"
            className="wh-btn wh-btn--primary"
            style={{ height: 24, padding: '0 9px', fontSize: 11.5 }}
            data-testid="fr-adopt-toast-goto"
            onClick={() => {
              const target = adoptToast;
              setAdoptToast(null);
              if (target.sessionId) {
                switchPage('session_workbench', target.sessionId);
              } else {
                switchPage('employees');
              }
            }}
          >
            {t('whisper.adopt.goToSessionBtn')}
          </button>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            style={{ width: 22, height: 22 }}
            aria-label={t('whisper.common.close')}
            onClick={() => setAdoptToast(null)}
          >
            <X size={12} strokeWidth={1.6} />
          </button>
        </div>
      ) : null}

      <FriendProfileModal
        open={myCardModalOpen}
        login={whisper.authCheck?.login || ''}
        profile={whisper.myProfile}
        saving={
          whisper.busyAction === 'save_profile' ||
          Boolean(selectedChannel && whisper.busyAction === `send_profile:${selectedChannel.channel_id}`)
        }
        canSendToCurrentFriend={Boolean(
          selectedChannel && selectedChannel.local_state === 'active' && whisper.authReady
        )}
        onClose={() => setMyCardModalOpen(false)}
        onSave={handleSaveMyProfile}
        onSaveAndSend={handleSaveAndSendProfile}
      />

      <FriendMetaModal
        channel={editMetaChannel}
        saving={Boolean(editMetaChannelId && whisper.busyAction === `meta:${editMetaChannelId}`)}
        onClose={() => setEditMetaChannelId(null)}
        onSave={handleSaveFriendMeta}
      />

      <AdoptGuidanceModal
        draft={adoptDraft}
        sessions={workbenchSessions}
        employees={employees}
        submitting={Boolean(adoptDraft && whisper.busyAction === `adopt:${adoptDraft.channelId}`)}
        onClose={() => setAdoptDraft(null)}
        onSubmit={handleAdoptSubmit}
      />

      <QuoteSnippetModal
        open={Boolean(quoteModalChannelId)}
        sessions={workbenchSessions}
        fetchSnippet={whisper.fetchSessionSnippet}
        onClose={() => setQuoteModalChannelId(null)}
        onAttach={(quote) => {
          if (quoteModalChannelId) {
            setAttachedQuoteByChannel((prev) => ({
              ...prev,
              [quoteModalChannelId]: quote,
            }));
            showToast(t('whisper.toast.quoteAttached'), 'success');
          }
          setQuoteModalChannelId(null);
        }}
      />

      <WhisperCloseModal
        open={Boolean(closeModalChannelId)}
        peerLabel={
          closeModalChannel
            ? getFriendDisplayName(closeModalChannel, t)
            : t('whisper.closeModal.defaultPeer')
        }
        closing={Boolean(closeModalChannelId && whisper.busyAction === `close:${closeModalChannelId}`)}
        onCancel={() => setCloseModalChannelId(null)}
        onConfirm={() => void handleConfirmClose()}
      />

      <GitHubSetupModal
        isOpen={ghModalOpen}
        onClose={() => setGhModalOpen(false)}
        ghStatus={ghStatus}
        onStatusChange={handleGhModalStatusChange}
        skipDataRepoAutoInit
      />
    </div>
  );
}
