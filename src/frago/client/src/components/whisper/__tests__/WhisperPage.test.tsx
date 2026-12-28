/**
 * WhisperPage（「好友」· `#/friends`）核心场景与安全红线组件单测（PM-RELEASE-20261228-SOCIAL-ASSIST-1）。
 *
 * 覆盖：
 * 1. 凭证门禁：`github_pat_` 实时拦截禁用提交、合法 `ghp_` 保存清空且零浏览器存储、
 *    GitHub CLI 入口复用 `GitHubSetupModal(skipDataRepoAutoInit=true)` 防串线、零原型 `wh-demo-bar`；
 * 2. 「+ 添加好友」二选一视图：生成邀请码清洗 `@` + 零浏览器存储 + 抢注红警；
 *    输入邀请码时误贴 10 位远程协助码实时拦截并提供一键跳「远程协助」；
 * 3. 专家名片、好友备注/擅长标签、代理指导建议卡（`agent_guidance`）发送与「交给我的代理执行…」
 *    （同时验证发给已有会话 + 交给数字员工 + 可点击直达 Toast）与「引用会话摘要请教」脱敏插入；
 * 4. 低权默认护栏：底部策略条绝不渲染 `change="allow"` 按钮；存在历史遗留 `change=allow` 时
 *    顶部亮起琥珀警示横幅并支持一键切回「一律拒绝」；移除好友二次确认弹窗。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import { usePageStore } from '@/stores/pageStore';
import { useUIStore } from '@/stores/uiStore';
import type { WhisperChannelProjection } from '@/ontology/readonlyProjection';

const mockCheckGhCli = vi.fn();
const mockTriggerDataRepoAutoInit = vi.fn();

vi.mock('@/api', async () => {
  const actual = await vi.importActual<typeof import('@/api')>('@/api');
  return {
    ...actual,
    checkGhCli: (...args: unknown[]) => mockCheckGhCli(...args),
    triggerDataRepoAutoInit: (...args: unknown[]) => mockTriggerDataRepoAutoInit(...args),
    getApiMode: () => 'http',
  };
});

vi.mock('@/hooks/useWorkbenchSessions', () => ({
  activityTs: (s: { last_active_at?: number }) => s.last_active_at ?? 0,
  useWorkbenchSessions: () => ({
    sessions: [
      {
        session_id: 'sess-bound-1',
        title: '好友联调工作会话',
        directory: '/Users/frago/repos/frago',
        last_active_at: Date.now(),
      },
    ],
    loading: false,
    reload: vi.fn(),
  }),
}));

vi.mock('@/hooks/useEmployees', () => ({
  useEmployeeList: () => ({
    employees: [
      {
        member_post_id: 'frago-frontend-developer',
        title: 'Frago 前端开发者',
        description: '负责 WebUI 与交互组件开发',
        cwd: '/Users/frago/repos/frago',
      },
    ],
    loading: false,
    error: null,
    reload: vi.fn(),
  }),
}));

import WhisperPage from '../WhisperPage';

function mkChannel(over: Partial<WhisperChannelProjection> = {}): WhisperChannelProjection {
  return {
    channel_id: 'ch_01',
    role: 'creator',
    state: 'active',
    local_state: 'active',
    own_login: 'alice',
    peer_login: 'bob',
    expected_peer: 'bob',
    own_gist_id: 'g_own',
    peer_gist_id: 'g_peer',
    session_id: null,
    sas_code: '482917',
    expires_at: Math.floor(Date.now() / 1000) + 86400,
    last_own_seq: 2,
    last_peer_seq: 1,
    created_at: Math.floor(Date.now() / 1000) - 300,
    updated_at: Math.floor(Date.now() / 1000) - 30,
    friend_alias: '老陈 · 提示词顾问',
    friend_tags: ['提示词工程', '员工设计'],
    friend_note: '擅长拆解复杂任务',
    peer_profile: null,
    last_message_preview: '看懂了，发一张指导卡给你',
    last_message_at: Math.floor(Date.now() / 1000) - 30,
    pending_deliveries: 0,
    delivered_count: 1,
    message_count: 2,
    unacked_cloud_frames: 1,
    peer_acked_own_seq: 1,
    unread_inbound_count: 0,
    rejected_unauthorized_count: 0,
    has_gap_warning: false,
    ...over,
  };
}

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function assertBrowserStorageClean() {
  const storageDump = JSON.stringify({
    local: Object.entries(localStorage),
    session: Object.entries(sessionStorage),
  });
  for (const needle of [
    'ghp_',
    'github_pat_',
    'fgw1_',
    'hs_key',
    'k_a2b',
    'k_b2a',
    'a_eph_priv',
  ]) {
    expect(storageDump).not.toContain(needle);
  }
}

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  usePageStore.setState({
    currentPage: 'whisper',
    currentWhisperChannelId: null,
    currentAssistCode: null,
  });
  useUIStore.setState({ toasts: [] });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('WhisperPage（「好友」）核心交互与安全红线', () => {
  it('场景 1：凭证门禁拦截 github_pat_、保存 ghp_ 零存储、GitHub CLI 不触发数据仓库自动初始化且零原型横条', async () => {
    let authed = false;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/api/friends/state')) {
        return jsonResponse({
          auth: {
            configured: authed,
            source: authed ? 'file' : null,
            token_type: authed ? 'classic_pat' : null,
            has_env: false,
            has_file: authed,
            fine_grained_warning: null,
            guidance: null,
          },
          policy: { read: 'allow', change: 'deny' },
          legacy_unsafe_change: false,
          ui_allowed_change: ['deny', 'ask'],
          my_profile: { display_name: '', specialties: [], bio: '', updated_at: 0 },
          interval_seconds: 10,
          channels: [],
        });
      }
      if (url.endsWith('/api/friends/auth/check')) {
        if (!authed) {
          return jsonResponse({ detail: '尚未绑定直连账号', trouble: 'auth_required' }, 401);
        }
        return jsonResponse({
          ok: true,
          login: 'alice',
          user_id: 1,
          source: 'file',
          token_type: 'classic_pat',
          scopes: ['gist'],
          has_gist_scope: true,
          fine_grained_warning: null,
          warnings: [],
        });
      }
      if (url.endsWith('/api/friends/auth/token') && method === 'POST') {
        const body = JSON.parse(String(init?.body || '{}'));
        expect(body.token).toBe('ghp_ValidClassicToken998877');
        authed = true;
        return jsonResponse({
          saved: true,
          check: {
            ok: true,
            login: 'alice',
            user_id: 1,
            source: 'file',
            token_type: 'classic_pat',
            scopes: ['gist'],
            has_gist_scope: true,
            fine_grained_warning: null,
            warnings: [],
          },
          status: {
            configured: true,
            source: 'file',
            token_type: 'classic_pat',
            has_env: false,
            has_file: true,
            fine_grained_warning: null,
            guidance: null,
          },
        });
      }
      return jsonResponse({});
    });

    mockCheckGhCli.mockResolvedValue({
      installed: true,
      authenticated: false,
      version: '2.65.0',
    });

    render(<WhisperPage />);

    expect(screen.queryByTestId('wh-state-switcher')).toBeNull();
    await waitFor(() => expect(screen.getByTestId('wh-auth-gate')).toBeTruthy());

    // 路径 A：打开 GitHub CLI 向导不触发 data-repo auto-init
    fireEvent.click(screen.getByTestId('wh-gh-connect-btn'));
    await waitFor(() => expect(screen.getByRole('dialog')).toBeTruthy());
    mockCheckGhCli.mockResolvedValue({
      installed: true,
      authenticated: true,
      verified: true,
      username: 'alice',
    });
    const checkNowBtns = screen.getAllByRole('button', { name: /我已登录|Check now|立即检测/i });
    fireEvent.click(checkNowBtns[0]);
    await waitFor(() => expect(mockCheckGhCli).toHaveBeenCalledWith(true));
    expect(mockTriggerDataRepoAutoInit).not.toHaveBeenCalled();

    const closeBtns = screen.getAllByRole('button', { name: /关闭|Close/i });
    fireEvent.click(closeBtns[0]);

    // 路径 B：github_pat_ 拦截禁用提交
    const patInput = screen.getByTestId('wh-pat-input') as HTMLInputElement;
    const saveBtn = screen.getByTestId('wh-pat-save-btn') as HTMLButtonElement;
    fireEvent.change(patInput, { target: { value: 'github_pat_11ABC_blocked' } });
    expect(screen.getByTestId('wh-pat-fine-grained-warn')).toBeTruthy();
    expect(saveBtn.disabled).toBe(true);

    // 改填合法 Classic PAT 解锁进入空态
    fireEvent.change(patInput, { target: { value: 'ghp_ValidClassicToken998877' } });
    expect(saveBtn.disabled).toBe(false);
    fireEvent.click(saveBtn);

    await waitFor(() => expect(screen.getByTestId('wh-empty-state')).toBeTruthy());
    expect(screen.getByTestId('wh-auth-pill').textContent).toContain('@alice');
    assertBrowserStorageClean();
  });

  it('场景 2：「+ 添加好友」二选一——生成邀请码防抢注零存储 + 误贴 10 位远程协助码即时拦截并可一键跳远程协助', async () => {
    const inviteToken = 'fgw1_eyJ2IjoxLCJnIjoiOGY0ZDJhN2MifQ_memoryOnlyToken';
    const waitingChannel = mkChannel({
      channel_id: 'ch_locked_1',
      local_state: 'awaiting_handshake',
      state: 'awaiting_handshake',
      peer_login: null,
      expected_peer: 'linus',
      sas_code: null,
      rejected_unauthorized_count: 1,
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/api/friends/state')) {
        return jsonResponse({
          auth: {
            configured: true,
            source: 'gh_cli',
            token_type: 'oauth',
            has_env: false,
            has_file: false,
            fine_grained_warning: null,
            guidance: null,
          },
          policy: { read: 'allow', change: 'deny' },
          legacy_unsafe_change: false,
          ui_allowed_change: ['deny', 'ask'],
          my_profile: { display_name: '', specialties: [], bio: '', updated_at: 0 },
          interval_seconds: 10,
          channels: [],
        });
      }
      if (url.endsWith('/api/friends/auth/check')) {
        return jsonResponse({
          ok: true,
          login: 'alice',
          user_id: 1,
          source: 'gh_cli',
          token_type: 'oauth',
          scopes: ['gist'],
          has_gist_scope: true,
          fine_grained_warning: null,
          warnings: [],
        });
      }
      if (url.endsWith('/api/friends/channels/open') && method === 'POST') {
        const body = JSON.parse(String(init?.body || '{}'));
        expect(body.expected_peer).toBe('linus');
        expect(body.session_id).toBe('');
        return jsonResponse({
          channel: waitingChannel,
          invite_token: inviteToken,
          a_pub_fingerprint: 'fp123',
          expires_at: waitingChannel.expires_at,
        });
      }
      if (url.endsWith('/api/friends/channels/ch_locked_1')) {
        return jsonResponse({
          channel: waitingChannel,
          security_alerts: [
            {
              event_type: 'handshake_rejected_unauthorized',
              occurred_at: 1798400100,
              comment_author: 'mallory-bot',
              reason: '非指定账号越权抢注',
            },
          ],
        });
      }
      return jsonResponse({});
    });

    render(<WhisperPage />);
    await waitFor(() => expect(screen.getByTestId('wh-empty-state')).toBeTruthy());

    // 先测「输入好友邀请码」页签误贴 10 位远程协助码的拦截与跳转
    fireEvent.click(screen.getByTestId('wh-empty-join-card'));
    await waitFor(() => expect(screen.getByTestId('wh-join-form')).toBeTruthy());
    fireEvent.change(screen.getByTestId('wh-join-token-input'), {
      target: { value: 'W4K9R7T2P8' },
    });
    expect(screen.getByTestId('wh-join-format-warn').textContent).toContain('10 位远程协助码');
    expect((screen.getByTestId('wh-join-submit-btn') as HTMLButtonElement).disabled).toBe(true);

    // 切到「生成我的好友邀请码」页签
    fireEvent.click(screen.getByTestId('fr-add-tab-share'));
    fireEvent.change(screen.getByTestId('wh-open-peer-input'), { target: { value: '@linus' } });
    fireEvent.click(screen.getByTestId('wh-open-submit-btn'));

    await waitFor(() => expect(screen.getByTestId('wh-invite-view')).toBeTruthy());
    expect(screen.getByTestId('wh-invite-token-box').textContent).toBe(inviteToken);
    expect(screen.getByTestId('wh-hijack-alert-banner').textContent).toContain('@mallory-bot');
    assertBrowserStorageClean();

    // 点击「+ 添加好友」→ 输入 10 位协助码 → 点击一键前往「远程协助」
    fireEvent.click(screen.getByTestId('fr-add-friend-btn'));
    fireEvent.click(screen.getByTestId('fr-add-tab-enter'));
    fireEvent.change(screen.getByTestId('wh-join-token-input'), {
      target: { value: 'W4K9R7T2P8' },
    });
    fireEvent.click(screen.getByTestId('fr-join-goto-assist-btn'));
    expect(usePageStore.getState().currentPage).toBe('vibe_teaming');
  });

  it('场景 3 & 4：代理指导建议卡 + 采纳执行 + 引用会话摘要脱敏 + 专家名片 + 零 change=allow 按钮 + 历史高危一键修复', async () => {
    let activeCh = mkChannel({
      channel_id: 'ch_chat_1',
      peer_login: 'chen',
      friend_alias: '老陈 · 提示词顾问',
      friend_tags: ['提示词工程', '员工设计'],
    });
    let policy = { read: 'allow', change: 'allow' };
    let legacyUnsafe = true;
    let myProfile = {
      display_name: 'Jamey',
      specialties: ['前端架构'],
      bio: '欢迎交流',
      updated_at: 1798400000,
    };
    const msgs = [
      {
        direction: 'inbound',
        seq: 1,
        sender_role: 'human',
        sender_login: 'chen',
        text: '建议把系统提示词拆成「目标、约束、输出格式」三段。',
        message_kind: 'agent_guidance',
        guidance_topic: 'prompt',
        sent_at: 1798400100,
        recorded_at: 1798400100,
      },
    ];
    let adoptedPayload: Record<string, unknown> | null = null;
    let sentBody: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/api/friends/state')) {
        return jsonResponse({
          auth: {
            configured: true,
            source: 'gh_cli',
            token_type: 'oauth',
            has_env: false,
            has_file: false,
            fine_grained_warning: null,
            guidance: null,
          },
          policy,
          legacy_unsafe_change: legacyUnsafe,
          ui_allowed_change: ['deny', 'ask'],
          my_profile: myProfile,
          interval_seconds: 10,
          channels: [activeCh],
        });
      }
      if (url.endsWith('/api/friends/auth/check')) {
        return jsonResponse({
          ok: true,
          login: 'alice',
          user_id: 1,
          source: 'gh_cli',
          token_type: 'oauth',
          scopes: ['gist'],
          has_gist_scope: true,
          fine_grained_warning: null,
          warnings: [],
        });
      }
      if (url.endsWith('/api/friends/channels/ch_chat_1')) {
        return jsonResponse({ channel: activeCh, security_alerts: [] });
      }
      if (url.includes('/api/friends/channels/ch_chat_1/messages')) {
        return jsonResponse({
          channel_id: 'ch_chat_1',
          messages: msgs,
          unread_inbound_count: 0,
          peer_acked_own_seq: 0,
          unacked_cloud_frames: 0,
        });
      }
      if (url.endsWith('/api/friends/policy') && method === 'PUT') {
        const body = JSON.parse(String(init?.body || '{}'));
        policy = { ...policy, ...body };
        legacyUnsafe = policy.change === 'allow';
        return jsonResponse({
          policy,
          legacy_unsafe_change: legacyUnsafe,
          ui_allowed_change: ['deny', 'ask'],
        });
      }
      if (url.endsWith('/api/friends/profile') && method === 'PUT') {
        const body = JSON.parse(String(init?.body || '{}'));
        myProfile = { ...myProfile, ...body, updated_at: 1798400500 };
        return jsonResponse({ my_profile: myProfile });
      }
      if (url.endsWith('/api/friends/channels/ch_chat_1/adopt') && method === 'POST') {
        adoptedPayload = JSON.parse(String(init?.body || '{}'));
        return jsonResponse({
          ok: true,
          target_type: adoptedPayload?.target_type ?? 'session',
          session_id: 'sess-bound-1',
          employee_id: adoptedPayload?.employee_id ?? null,
          handle: null,
          result: {},
        });
      }
      if (url.includes('/api/friends/sessions/sess-bound-1/snippet')) {
        return jsonResponse({
          session_id: 'sess-bound-1',
          title: '好友联调工作会话',
          turns_included: 2,
          snippet_text: '用户：如何把提示词拆清？\n代理：当前卡在约束冲突 [REDACTED]',
          redacted_count: 1,
        });
      }
      if (url.endsWith('/api/friends/channels/ch_chat_1/send') && method === 'POST') {
        sentBody = JSON.parse(String(init?.body || '{}'));
        msgs.push({
          direction: 'outbound',
          seq: 2,
          sender_role: 'human',
          sender_login: 'alice',
          text: String(sentBody?.text ?? ''),
          message_kind: String(sentBody?.message_kind ?? 'chat'),
          guidance_topic: String(sentBody?.guidance_topic ?? ''),
          sent_at: 1798400600,
          recorded_at: 1798400600,
        });
        return jsonResponse({
          channel_id: 'ch_chat_1',
          seq: 2,
          sender_role: 'human',
          message_kind: sentBody?.message_kind ?? 'chat',
          guidance_topic: sentBody?.guidance_topic ?? '',
          sent_at: 1798400600,
          channel: activeCh,
        });
      }
      if (url.endsWith('/api/friends/channels/ch_chat_1/close') && method === 'POST') {
        activeCh = mkChannel({ ...activeCh, state: 'closed', local_state: 'closed' });
        return jsonResponse({ channel: activeCh });
      }
      return jsonResponse({});
    });

    render(<WhisperPage />);

    // 1. 历史遗留高危 change=allow 琥珀警示横幅 -> 一键切回「一律拒绝」
    await waitFor(() => expect(screen.getByTestId('fr-legacy-allow-banner')).toBeTruthy());
    fireEvent.click(screen.getByTestId('fr-legacy-fix-btn'));
    await waitFor(() => expect(screen.queryByTestId('fr-legacy-allow-banner')).toBeNull());

    // 2. 展开底部策略条：严禁出现 change="allow" 按钮
    fireEvent.click(screen.getByTestId('fr-policy-toggle'));
    await waitFor(() => expect(screen.getByTestId('fr-policy-detail')).toBeTruthy());
    expect(screen.getByTestId('wh-pol-change-deny')).toBeTruthy();
    expect(screen.getByTestId('wh-pol-change-ask')).toBeTruthy();
    expect(screen.queryByTestId('wh-pol-change-allow')).toBeNull();
    expect(screen.getByTestId('wh-pol-hardline')).toBeTruthy();

    // 3. 结构化「代理指导建议卡」渲染 + 点「交给我的代理执行…」-> 切数字员工/已有会话提交 -> 带直达按钮 Toast
    expect(screen.getByTestId('fr-guide-card-inbound-1')).toBeTruthy();
    fireEvent.click(screen.getByTestId('fr-adopt-btn-1'));
    await waitFor(() => expect(screen.getByTestId('fr-adopt-modal')).toBeTruthy());

    // 验证数字员工选项卡可用，然后切回已有会话提交
    fireEvent.click(screen.getByTestId('fr-adopt-mode-employee'));
    expect(screen.getByTestId('fr-adopt-emp-frago-frontend-developer')).toBeTruthy();
    fireEvent.click(screen.getByTestId('fr-adopt-mode-session'));
    fireEvent.click(screen.getByTestId('fr-adopt-confirm-btn'));

    await waitFor(() => expect(screen.getByTestId('fr-adopt-toast')).toBeTruthy());
    expect(adoptedPayload).toMatchObject({
      target_type: 'session',
      session_id: 'sess-bound-1',
    });

    // 4. 我的专家名片弹窗保存
    fireEvent.click(screen.getByTestId('fr-mycard-btn'));
    await waitFor(() => expect(screen.getByTestId('fr-mycard-modal')).toBeTruthy());
    fireEvent.change(screen.getByTestId('fr-mycard-name'), { target: { value: 'Jamey · 架构师' } });
    fireEvent.click(screen.getByTestId('fr-mycard-save'));
    await waitFor(() => expect(screen.queryByTestId('fr-mycard-modal')).toBeNull());

    // 5. 引用会话摘要请教（脱敏预览槽）+ 代理指导建议模式发出
    fireEvent.click(screen.getByTestId('fr-open-quote-btn'));
    await waitFor(() => expect(screen.getByTestId('fr-quote-redacted-notice')).toBeTruthy());
    fireEvent.click(screen.getByTestId('fr-quote-insert-btn'));
    await waitFor(() => expect(screen.getByTestId('fr-attached-quote-slot')).toBeTruthy());

    fireEvent.click(screen.getByTestId('fr-mode-guidance'));
    fireEvent.click(screen.getByTestId('fr-topic-employee'));
    fireEvent.change(screen.getByTestId('wh-composer-input'), {
      target: { value: '帮我看下这个员工职责拆分' },
    });
    fireEvent.click(screen.getByTestId('wh-send-btn'));
    await waitFor(() => expect(sentBody).not.toBeNull());
    const sent = sentBody as unknown as Record<string, unknown>;
    expect(sent).toMatchObject({
      message_kind: 'agent_guidance',
      guidance_topic: 'employee',
    });
    expect(String(sent.text)).toContain('[REDACTED]');

    // 6. 移除好友二次确认弹窗 -> 终态只读
    fireEvent.click(screen.getByTestId('wh-close-channel-btn'));
    await waitFor(() => expect(screen.getByTestId('wh-close-modal')).toBeTruthy());
    fireEvent.click(screen.getByTestId('wh-close-confirm-btn'));
    await waitFor(() => expect(screen.getByTestId('wh-terminal-readonly-bar')).toBeTruthy());
  });

  it('DEF-01 / DEF-02 / OBS-02 回归：getSessionSnippet 兼容旧 snippet 字段、移动端顶栏收口与未知通道零 400 请求', async () => {
    const activeCh = mkChannel({ channel_id: 'ch_compat_1', peer_login: 'bob' });
    const requestedUrls: string[] = [];

    // 先验证 OBS-02：带未知 currentWhisperChannelId 进入空列表时不发 /channels/{unknown} 与 /messages
    usePageStore.setState({
      currentPage: 'whisper',
      currentWhisperChannelId: 'ch_nonexistent_stale',
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      requestedUrls.push(url);
      if (url.endsWith('/api/friends/state')) {
        return jsonResponse({
          auth: {
            configured: true,
            source: 'file',
            token_type: 'classic_pat',
            has_env: false,
            has_file: true,
            fine_grained_warning: null,
            guidance: null,
          },
          policy: { read: 'allow', change: 'deny' },
          legacy_unsafe_change: false,
          ui_allowed_change: ['deny', 'ask'],
          my_profile: { display_name: '', specialties: ['排障'], bio: '', updated_at: 0 },
          interval_seconds: 10,
          channels: [activeCh],
        });
      }
      if (url.endsWith('/api/friends/auth/check')) {
        return jsonResponse({
          ok: true,
          login: 'alice',
          user_id: 1,
          source: 'file',
          token_type: 'classic_pat',
          scopes: ['gist'],
          has_gist_scope: true,
          fine_grained_warning: null,
          warnings: [],
        });
      }
      if (url.endsWith('/api/friends/channels/ch_compat_1')) {
        return jsonResponse({ channel: activeCh, security_alerts: [] });
      }
      if (url.includes('/api/friends/channels/ch_compat_1/messages')) {
        return jsonResponse({
          channel_id: 'ch_compat_1',
          messages: [],
          unread_inbound_count: 0,
          peer_acked_own_seq: 0,
          unacked_cloud_frames: 0,
        });
      }
      if (url.includes('/api/friends/sessions/sess-bound-1/snippet')) {
        // 仅返回旧键 snippet（无 snippet_text 与 title）验证前端兜底兼容
        return jsonResponse({
          session_id: 'sess-bound-1',
          turns_included: 3,
          snippet: '【向好友请教 · 会话摘要】\n- 我：排查 [已脱敏密钥] 报错',
          redacted_count: 1,
        });
      }
      return jsonResponse({});
    });

    render(<WhisperPage />);
    await waitFor(() => expect(screen.getByTestId('wh-chat-header')).toBeTruthy());

    // OBS-02：严禁为不存在的 ch_nonexistent_stale 发任何请求
    expect(requestedUrls.some((u) => u.includes('ch_nonexistent_stale'))).toBe(false);

    // DEF-02：移动端返回按钮文案收口为「返回」，auth pill 前缀包入 .wh-auth-prefix 供窄屏隐藏
    expect(screen.getByTestId('wh-mob-back').textContent?.trim()).toBe('返回');
    const authPill = screen.getByTestId('wh-auth-pill');
    expect(authPill.querySelector('.wh-auth-prefix')?.textContent).toContain('隐私直连');
    expect(authPill.textContent).toContain('@alice');

    // DEF-01：兼容旧 snippet 字段，正文非空且「插入草稿预览槽」按钮可用
    fireEvent.click(screen.getByTestId('fr-open-quote-btn'));
    await waitFor(() => expect(screen.getByTestId('fr-quote-redacted-notice')).toBeTruthy());
    const draftTa = screen.getByTestId('fr-quote-draft-ta') as HTMLTextAreaElement;
    expect(draftTa.value).toContain('排查 [已脱敏密钥] 报错');
    expect((screen.getByTestId('fr-quote-insert-btn') as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(screen.getByTestId('fr-quote-insert-btn'));
    await waitFor(() => expect(screen.getByTestId('fr-attached-quote-slot')).toBeTruthy());
  });
});
