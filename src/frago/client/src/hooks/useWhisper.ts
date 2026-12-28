/**
 * `useWhisper` — 好友（`#/friends`，兼容 `#/whisper`）前端唯一状态编排 Hook。
 *
 * 严格遵守 PM-RELEASE-20261228-SOCIAL-ASSIST-1 约束：
 * 1. 非双真源，一轻源：所有好友通道/名片/策略/消息/告警均通过 `api/whisper.ts` 白名单投影入态；
 * 2. 零敏感数据持久化：一次性 `fgw1_` 邀请码仅存非持久化内存 `Map<channel_id, string>`，
 *    离开 `awaiting_handshake` 或页面刷新即刻清除，绝不写入任何浏览器存储；
 * 3. 低权默认：前端策略缺省 `change: 'deny'`，界面严禁向后端发送 `change: 'allow'`；
 *    存在历史遗留高危 `change='allow'` 时暴露 `legacyUnsafeChange` 与 `fixLegacyUnsafeChange`；
 * 4. 可见态节制轮询：仅当好友页处于当前展示页、`document.visibilityState === 'visible'`
 *    且存在待确认或活跃查看好友时按 5 秒刷新；无好友时停止轮询。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  WhisperApiError,
  adoptFriendGuidance,
  checkWhisperAuth,
  checkWhisperChannel,
  clearWhisperToken,
  closeWhisperChannel,
  confirmWhisperChannel,
  getSessionSnippet,
  getWhisperChannel,
  getWhisperMessages,
  getWhisperState,
  joinWhisperChannel,
  openWhisperChannel,
  rejectWhisperChannel,
  saveWhisperToken,
  sendMyProfile,
  sendWhisperMessage,
  syncAllWhisperChannels,
  syncWhisperChannel,
  updateChannelMeta,
  updateMyProfile,
  updateWhisperPolicy,
  type FriendAdoptGuidancePayload,
  type FriendAdoptGuidanceResponse,
  type FriendChannelMetaPayload,
  type FriendProfileUpdatePayload,
  type FriendSendProfileResponse,
  type FriendSessionSnippetResponse,
  type WhisperAuthCheckResult,
  type WhisperAuthStatus,
  type WhisperCheckChannelResponse,
  type WhisperClearTokenResponse,
  type WhisperOpenChannelRequest,
  type WhisperSaveTokenResponse,
  type WhisperSendMessageOptions,
  type WhisperSyncChannelResponse,
  type WhisperTrouble,
} from '@/api/whisper';
import {
  emptyFriendProfile,
  isLegacyUnsafeWhisperChange,
  isWhisperTerminalState,
  type FriendProfileProjection,
  type WhisperChannelProjection,
  type WhisperMessageProjection,
  type WhisperPolicyChange,
  type WhisperPolicyProjection,
  type WhisperPolicyRead,
  type WhisperSecurityAlertProjection,
  type WhisperUiPolicyChange,
} from '@/ontology/readonlyProjection';

export { WhisperApiError };
export type {
  FriendAdoptGuidancePayload,
  FriendAdoptGuidanceResponse,
  FriendChannelMetaPayload,
  FriendProfileUpdatePayload,
  FriendSendProfileResponse,
  FriendSessionSnippetResponse,
  WhisperAuthCheckResult,
  WhisperAuthStatus,
  WhisperCheckChannelResponse,
  WhisperClearTokenResponse,
  WhisperSaveTokenResponse,
  WhisperSendMessageOptions,
  WhisperSyncChannelResponse,
  WhisperTrouble,
};

export const WHISPER_POLL_INTERVAL_MS = 5_000;

export type WhisperAuthIssueKind =
  | null
  | 'unconfigured'
  | 'fine_grained_pat'
  | 'missing_gist'
  | 'auth_invalid'
  | 'permission_denied';

export interface UseWhisperOptions {
  /** 当前页面是否处于可见活跃页（用于 PageHost / OsV2Shell 保活时暂停后台页轮询）。 */
  isActivePage: boolean;
  /** 当前路由选中的好友通道 ID。 */
  selectedChannelId: string | null;
  /** 通道由待确认态自动激活为 active 时触发（供页面展示轻提示）。 */
  onChannelAutoActivated?: (channel: WhisperChannelProjection) => void;
}

function isHandshakePending(state: string): boolean {
  return (
    state === 'awaiting_handshake' ||
    state === 'awaiting_confirmation' ||
    state === 'pending_activation'
  );
}

export function useWhisper({
  isActivePage,
  selectedChannelId,
  onChannelAutoActivated,
}: UseWhisperOptions) {
  const [loading, setLoading] = useState(true);
  const [authStatus, setAuthStatus] = useState<WhisperAuthStatus | null>(null);
  const [authCheck, setAuthCheck] = useState<WhisperAuthCheckResult | null>(null);
  const [authChecking, setAuthChecking] = useState(false);
  const [authErrorTrouble, setAuthErrorTrouble] = useState<WhisperTrouble | null>(null);
  const [authErrorDetail, setAuthErrorDetail] = useState<string | null>(null);

  const [policy, setPolicy] = useState<WhisperPolicyProjection>({ read: 'allow', change: 'deny' });
  const [legacyUnsafeChange, setLegacyUnsafeChange] = useState(false);
  const [uiAllowedChange, setUiAllowedChange] = useState<WhisperUiPolicyChange[]>(['deny', 'ask']);
  const [policySaving, setPolicySaving] = useState(false);

  const [myProfile, setMyProfile] = useState<FriendProfileProjection>(() => emptyFriendProfile());
  const [channels, setChannels] = useState<WhisperChannelProjection[]>([]);
  const [alertsByChannel, setAlertsByChannel] = useState<
    Record<string, WhisperSecurityAlertProjection[]>
  >({});
  const [messagesByChannel, setMessagesByChannel] = useState<
    Record<string, WhisperMessageProjection[]>
  >({});
  const [messagesLoading, setMessagesLoading] = useState(false);

  /**
   * 一次性 `fgw1_` 好友邀请码：严格仅驻留非持久化组件内存 Map；
   * 离开 `awaiting_handshake` 时立即删除，页面刷新自动消散，绝不落浏览器存储。
   */
  const [inviteTokens, setInviteTokens] = useState<Map<string, string>>(() => new Map());

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [dismissedGapIds, setDismissedGapIds] = useState<Record<string, boolean>>({});

  const mountedRef = useRef(true);
  const prevStateByIdRef = useRef<Map<string, string>>(new Map());
  const pollInFlightRef = useRef(false);
  const onActivatedRef = useRef(onChannelAutoActivated);
  onActivatedRef.current = onChannelAutoActivated;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const pruneInviteTokens = useCallback((nextChannels: WhisperChannelProjection[]) => {
    const waitingIds = new Set(
      nextChannels
        .filter((ch) => ch.local_state === 'awaiting_handshake')
        .map((ch) => ch.channel_id)
    );
    setInviteTokens((prev) => {
      if (prev.size === 0) return prev;
      let changed = false;
      const next = new Map<string, string>();
      for (const [cid, tok] of prev.entries()) {
        if (waitingIds.has(cid)) {
          next.set(cid, tok);
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, []);

  const applyChannelList = useCallback(
    (nextChannels: WhisperChannelProjection[], emitActivationNotice = false) => {
      if (emitActivationNotice) {
        const prevMap = prevStateByIdRef.current;
        for (const ch of nextChannels) {
          const prevLocal = prevMap.get(ch.channel_id);
          if (prevLocal && isHandshakePending(prevLocal) && ch.local_state === 'active') {
            onActivatedRef.current?.(ch);
          }
        }
      }
      const nextPrev = new Map<string, string>();
      for (const ch of nextChannels) {
        nextPrev.set(ch.channel_id, ch.local_state);
      }
      prevStateByIdRef.current = nextPrev;
      setChannels(nextChannels);
      pruneInviteTokens(nextChannels);
    },
    [pruneInviteTokens]
  );

  const upsertChannel = useCallback(
    (updated: WhisperChannelProjection, emitActivationNotice = false) => {
      const prevLocal = prevStateByIdRef.current.get(updated.channel_id);
      if (
        emitActivationNotice &&
        prevLocal &&
        isHandshakePending(prevLocal) &&
        updated.local_state === 'active'
      ) {
        onActivatedRef.current?.(updated);
      }
      prevStateByIdRef.current.set(updated.channel_id, updated.local_state);
      setChannels((prev) => {
        const idx = prev.findIndex((c) => c.channel_id === updated.channel_id);
        return idx >= 0
          ? [...prev.slice(0, idx), updated, ...prev.slice(idx + 1)]
          : [updated, ...prev];
      });
      if (updated.local_state !== 'awaiting_handshake') {
        setInviteTokens((prev) => {
          if (!prev.has(updated.channel_id)) return prev;
          const next = new Map(prev);
          next.delete(updated.channel_id);
          return next;
        });
      }
    },
    []
  );

  const runAuthCheck = useCallback(async (): Promise<WhisperAuthCheckResult | null> => {
    setAuthChecking(true);
    try {
      const res = await checkWhisperAuth();
      if (!mountedRef.current) return null;
      setAuthCheck(res);
      setAuthErrorTrouble(null);
      setAuthErrorDetail(null);
      return res;
    } catch (err) {
      if (!mountedRef.current) return null;
      if (err instanceof WhisperApiError) {
        if (
          err.trouble === 'auth_required' ||
          err.trouble === 'auth_invalid' ||
          err.trouble === 'fine_grained_pat' ||
          err.trouble === 'permission_denied'
        ) {
          setAuthCheck(null);
          setAuthErrorTrouble(err.trouble);
          setAuthErrorDetail(err.message);
        }
      }
      return null;
    } finally {
      if (mountedRef.current) setAuthChecking(false);
    }
  }, []);

  const loadState = useCallback(
    async (options?: { verifyAuth?: boolean; emitActivationNotice?: boolean }) => {
      try {
        const snap = await getWhisperState();
        if (!mountedRef.current) return null;
        setAuthStatus(snap.auth);
        setPolicy(snap.policy);
        setLegacyUnsafeChange(
          snap.legacy_unsafe_change || isLegacyUnsafeWhisperChange(snap.policy)
        );
        setUiAllowedChange(snap.ui_allowed_change);
        setMyProfile(snap.my_profile);
        applyChannelList(snap.channels, options?.emitActivationNotice === true);
        if (!snap.auth.configured) {
          setAuthCheck(null);
        } else if (options?.verifyAuth) {
          void runAuthCheck();
        }
        return snap;
      } finally {
        if (mountedRef.current) setLoading(false);
      }
    },
    [applyChannelList, runAuthCheck]
  );

  // 首屏立即离线加载 `/api/friends/state`，已配置时后台静默在线验真
  useEffect(() => {
    void loadState({ verifyAuth: true });
  }, [loadState]);

  const loadChannelDetail = useCallback(
    async (channelId: string) => {
      try {
        const detail = await getWhisperChannel(channelId);
        if (!mountedRef.current) return null;
        upsertChannel(detail.channel, false);
        setAlertsByChannel((prev) => ({
          ...prev,
          [channelId]: detail.security_alerts,
        }));
        return detail;
      } catch {
        return null;
      }
    },
    [upsertChannel]
  );

  const loadChannelMessages = useCallback(
    async (channelId: string, options?: { markRead?: boolean; silent?: boolean }) => {
      if (!options?.silent) setMessagesLoading(true);
      try {
        const res = await getWhisperMessages(channelId, {
          limit: 200,
          mark_read: options?.markRead === true,
        });
        if (!mountedRef.current) return null;
        setMessagesByChannel((prev) => ({
          ...prev,
          [channelId]: res.messages,
        }));
        setChannels((prev) =>
          prev.map((ch) =>
            ch.channel_id === channelId
              ? {
                  ...ch,
                  unread_inbound_count: res.unread_inbound_count,
                  peer_acked_own_seq: res.peer_acked_own_seq,
                  unacked_cloud_frames: res.unacked_cloud_frames,
                }
              : ch
          )
        );
        return res;
      } catch {
        return null;
      } finally {
        if (!options?.silent && mountedRef.current) setMessagesLoading(false);
      }
    },
    []
  );

  const selectedChannel = useMemo(
    () => channels.find((c) => c.channel_id === selectedChannelId) ?? null,
    [channels, selectedChannelId]
  );

  useEffect(() => {
    if (!selectedChannelId || loading || !selectedChannel) return;
    void loadChannelDetail(selectedChannelId);
    if (
      selectedChannel.local_state === 'active' ||
      isWhisperTerminalState(selectedChannel.local_state) ||
      selectedChannel.message_count > 0
    ) {
      void loadChannelMessages(selectedChannelId, { markRead: true });
    }
  }, [
    selectedChannelId,
    loading,
    selectedChannel?.channel_id,
    selectedChannel?.local_state,
    loadChannelDetail,
    loadChannelMessages,
  ]);

  const authIssue: WhisperAuthIssueKind = useMemo(() => {
    if (authErrorTrouble === 'fine_grained_pat') return 'fine_grained_pat';
    if (authErrorTrouble === 'auth_invalid') return 'auth_invalid';
    if (authErrorTrouble === 'permission_denied') return 'permission_denied';
    if (authErrorTrouble === 'auth_required') return 'unconfigured';

    if (authStatus && !authStatus.configured) return 'unconfigured';
    if (
      authStatus?.token_type === 'fine_grained_pat' ||
      authCheck?.token_type === 'fine_grained_pat'
    ) {
      return 'fine_grained_pat';
    }
    if (authCheck && authCheck.has_gist_scope === false) {
      return 'missing_gist';
    }
    return null;
  }, [authErrorTrouble, authStatus, authCheck]);

  const authReady = Boolean(authStatus?.configured) && authIssue === null;

  const hasHandshakePendingChannel = useMemo(
    () => channels.some((c) => isHandshakePending(c.local_state)),
    [channels]
  );

  const shouldPoll =
    isActivePage &&
    authReady &&
    (hasHandshakePendingChannel ||
      (selectedChannel !== null && selectedChannel.local_state === 'active'));

  const runPollTick = useCallback(async () => {
    if (pollInFlightRef.current) return;
    if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
    pollInFlightRef.current = true;
    try {
      const target = selectedChannel;
      if (
        target &&
        !isWhisperTerminalState(target.local_state) &&
        target.local_state !== 'awaiting_confirmation'
      ) {
        try {
          const synced = await syncWhisperChannel(target.channel_id);
          if (!mountedRef.current) return;
          upsertChannel(synced.channel, true);
          if (
            synced.channel.rejected_unauthorized_count > 0 ||
            synced.outcome.rejected_unauthorized > 0 ||
            synced.outcome.gap_detected
          ) {
            void loadChannelDetail(target.channel_id);
          }
          if (
            synced.outcome.received > 0 ||
            synced.outcome.swept_acked_frames > 0 ||
            synced.outcome.activated
          ) {
            void loadChannelMessages(target.channel_id, { markRead: true, silent: true });
          }
        } catch (err) {
          if (
            err instanceof WhisperApiError &&
            (err.trouble === 'auth_required' || err.trouble === 'auth_invalid')
          ) {
            setAuthErrorTrouble(err.trouble);
            setAuthErrorDetail(err.message);
          }
        }
      }
      await loadState({ verifyAuth: false, emitActivationNotice: true });
    } finally {
      pollInFlightRef.current = false;
    }
  }, [selectedChannel, upsertChannel, loadChannelDetail, loadChannelMessages, loadState]);

  useEffect(() => {
    if (!shouldPoll) return;
    const timer = window.setInterval(() => {
      void runPollTick();
    }, WHISPER_POLL_INTERVAL_MS);

    const onVisibility = () => {
      if (document.visibilityState === 'visible') {
        void runPollTick();
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [shouldPoll, runPollTick]);

  // ── 写操作封装 ───────────────────────────────────────────────────────────

  const handleSaveToken = useCallback(
    async (token: string): Promise<WhisperSaveTokenResponse> => {
      setBusyAction('save_token');
      try {
        const res = await saveWhisperToken(token);
        if (mountedRef.current) {
          setAuthStatus(res.status);
          setAuthCheck(res.check);
          setAuthErrorTrouble(null);
          setAuthErrorDetail(null);
        }
        await loadState({ verifyAuth: false });
        return res;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [loadState]
  );

  const handleClearToken = useCallback(async (): Promise<WhisperClearTokenResponse> => {
    setBusyAction('clear_token');
    try {
      const res = await clearWhisperToken();
      if (mountedRef.current) {
        setAuthStatus(res.status);
        setAuthErrorTrouble(null);
        setAuthErrorDetail(null);
        if (!res.status.configured) {
          setAuthCheck(null);
        } else {
          void runAuthCheck();
        }
      }
      return res;
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }, [runAuthCheck]);

  const handleUpdatePolicy = useCallback(
    async (patch: { read?: WhisperPolicyRead; change?: WhisperPolicyChange }) => {
      // 前端硬护栏：好友界面绝不允许提交 change='allow'
      if (patch.change === 'allow') {
        return policy;
      }
      const prev = policy;
      const prevLegacy = legacyUnsafeChange;
      const optimistic: WhisperPolicyProjection = {
        read: patch.read ?? prev.read,
        change: patch.change ?? prev.change,
      };
      setPolicy(optimistic);
      if (patch.change) {
        setLegacyUnsafeChange(false);
      }
      setPolicySaving(true);
      try {
        const res = await updateWhisperPolicy(patch);
        if (mountedRef.current) {
          setPolicy(res.policy);
          setLegacyUnsafeChange(res.legacy_unsafe_change);
          setUiAllowedChange(res.ui_allowed_change);
        }
        return res.policy;
      } catch (err) {
        if (mountedRef.current) {
          setPolicy(prev);
          setLegacyUnsafeChange(prevLegacy);
        }
        throw err;
      } finally {
        if (mountedRef.current) setPolicySaving(false);
      }
    },
    [policy, legacyUnsafeChange]
  );

  const handleFixLegacyUnsafeChange = useCallback(async () => {
    return handleUpdatePolicy({ change: 'deny' });
  }, [handleUpdatePolicy]);

  const handleSaveMyProfile = useCallback(async (payload: FriendProfileUpdatePayload) => {
    setBusyAction('save_profile');
    try {
      const updated = await updateMyProfile(payload);
      if (mountedRef.current) {
        setMyProfile(updated);
      }
      return updated;
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }, []);

  const handleSaveChannelMeta = useCallback(
    async (channelId: string, payload: FriendChannelMetaPayload) => {
      setBusyAction(`meta:${channelId}`);
      try {
        const updated = await updateChannelMeta(channelId, payload);
        if (mountedRef.current) {
          upsertChannel(updated, false);
        }
        return updated;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel]
  );

  const handleSendProfileCard = useCallback(
    async (channelId: string) => {
      setBusyAction(`send_profile:${channelId}`);
      try {
        const res = await sendMyProfile(channelId);
        if (mountedRef.current) {
          upsertChannel(res.channel, false);
          await loadChannelMessages(channelId, { markRead: true, silent: true });
        }
        return res;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel, loadChannelMessages]
  );

  const handleAdoptGuidance = useCallback(
    async (
      channelId: string,
      payload: FriendAdoptGuidancePayload
    ): Promise<FriendAdoptGuidanceResponse> => {
      setBusyAction(`adopt:${channelId}`);
      try {
        return await adoptFriendGuidance(channelId, payload);
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    []
  );

  const handleFetchSessionSnippet = useCallback(
    async (sessionId: string, turns = 3): Promise<FriendSessionSnippetResponse> => {
      return getSessionSnippet(sessionId, turns);
    },
    []
  );

  const handleOpenChannel = useCallback(
    async (req: WhisperOpenChannelRequest) => {
      setBusyAction('open');
      try {
        const res = await openWhisperChannel(req);
        if (mountedRef.current) {
          upsertChannel(res.channel, false);
          if (res.invite_token) {
            setInviteTokens((prev) => {
              const next = new Map(prev);
              next.set(res.channel.channel_id, res.invite_token);
              return next;
            });
          }
        }
        return res;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel]
  );

  const handleJoinChannel = useCallback(
    async (inviteToken: string, sessionId = '') => {
      setBusyAction('join');
      try {
        const res = await joinWhisperChannel({
          invite_token: inviteToken,
          session_id: sessionId,
        });
        if (mountedRef.current) {
          upsertChannel(res.channel, false);
        }
        return res;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel]
  );

  const handleConfirmChannel = useCallback(
    async (channelId: string) => {
      setBusyAction(`confirm:${channelId}`);
      try {
        const updated = await confirmWhisperChannel(channelId);
        if (mountedRef.current) {
          upsertChannel(updated, false);
          void loadChannelMessages(channelId, { markRead: true, silent: true });
        }
        return updated;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel, loadChannelMessages]
  );

  const handleRejectChannel = useCallback(
    async (channelId: string) => {
      setBusyAction(`reject:${channelId}`);
      try {
        const updated = await rejectWhisperChannel(channelId);
        if (mountedRef.current) {
          upsertChannel(updated, false);
        }
        return updated;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel]
  );

  const handleCloseChannel = useCallback(
    async (channelId: string) => {
      setBusyAction(`close:${channelId}`);
      try {
        const updated = await closeWhisperChannel(channelId);
        if (mountedRef.current) {
          upsertChannel(updated, false);
        }
        return updated;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel]
  );

  const handleSendMessage = useCallback(
    async (
      channelId: string,
      text: string,
      options?: Pick<WhisperSendMessageOptions, 'messageKind' | 'guidanceTopic'>
    ) => {
      setBusyAction(`send:${channelId}`);
      try {
        const res = await sendWhisperMessage(channelId, text, {
          senderRole: 'human',
          messageKind: options?.messageKind ?? 'chat',
          guidanceTopic: options?.guidanceTopic ?? '',
        });
        if (mountedRef.current) {
          upsertChannel(res.channel, false);
          await loadChannelMessages(channelId, { markRead: true, silent: true });
        }
        return res;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel, loadChannelMessages]
  );

  const handleSyncChannel = useCallback(
    async (channelId: string) => {
      setBusyAction(`sync:${channelId}`);
      try {
        const res = await syncWhisperChannel(channelId);
        if (mountedRef.current) {
          upsertChannel(res.channel, false);
          await loadChannelDetail(channelId);
          if (res.channel.local_state === 'active' || res.outcome.received > 0) {
            await loadChannelMessages(channelId, { markRead: true, silent: true });
          }
        }
        return res;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel, loadChannelDetail, loadChannelMessages]
  );

  const handleCheckChannel = useCallback(
    async (channelId: string) => {
      setBusyAction(`check:${channelId}`);
      try {
        const res = await checkWhisperChannel(channelId, true);
        if (mountedRef.current) {
          upsertChannel(res.channel, false);
          await loadChannelDetail(channelId);
          await loadChannelMessages(channelId, { markRead: true, silent: true });
        }
        return res;
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [upsertChannel, loadChannelDetail, loadChannelMessages]
  );

  const handleSyncAll = useCallback(async () => {
    setBusyAction('sync_all');
    try {
      const res = await syncAllWhisperChannels();
      if (mountedRef.current) {
        applyChannelList(res.channels, true);
      }
      return res;
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }, [applyChannelList]);

  const dismissGapWarning = useCallback((channelId: string) => {
    setDismissedGapIds((prev) => ({ ...prev, [channelId]: true }));
  }, []);

  return {
    loading,
    authStatus,
    authCheck,
    authChecking,
    authIssue,
    authErrorDetail,
    authReady,
    policy,
    legacyUnsafeChange,
    uiAllowedChange,
    policySaving,
    myProfile,
    channels,
    selectedChannel,
    alertsByChannel,
    messagesByChannel,
    messagesLoading,
    inviteTokens,
    busyAction,
    dismissedGapIds,
    loadState,
    runAuthCheck,
    loadChannelDetail,
    loadChannelMessages,
    saveToken: handleSaveToken,
    clearToken: handleClearToken,
    updatePolicy: handleUpdatePolicy,
    fixLegacyUnsafeChange: handleFixLegacyUnsafeChange,
    saveMyProfile: handleSaveMyProfile,
    saveChannelMeta: handleSaveChannelMeta,
    sendProfileCard: handleSendProfileCard,
    adoptGuidance: handleAdoptGuidance,
    fetchSessionSnippet: handleFetchSessionSnippet,
    openChannel: handleOpenChannel,
    joinChannel: handleJoinChannel,
    confirmChannel: handleConfirmChannel,
    rejectChannel: handleRejectChannel,
    closeChannel: handleCloseChannel,
    sendMessage: handleSendMessage,
    syncChannel: handleSyncChannel,
    checkChannel: handleCheckChannel,
    syncAll: handleSyncAll,
    dismissGapWarning,
  };
}
