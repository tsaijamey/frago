/**
 * LaunchEmployeeDialog — 极简收敛版「新建 Employee 会话」统一宽浮窗。
 *
 * 严格对齐 PM-RELEASE-20261202-EMPLOYEE-GRID-MODAL-1（阶段 2 + 阶段 3）：
 * 1. 全站统一宽浮窗基准（`--modal-w: min(920px, 90vw)` × `--modal-h: min(84vh, 800px)`）；
 * 2. 顶栏紧凑呈现：员工 24px 圆形头像 + 标题 + 右上角「详情设置」直达入口 + 关闭；
 * 3. 视觉绝对重心为任务输入区（复用 `PromptComposerBox`，支持附件与 `/` 挑 skill）；
 * 4. 底部仅保留单行按需展开的轻量次级参数条（本次内核紧凑下拉 + 工作目录紧凑胶囊），
 *    彻底移除重复内核归属横幅、5 按钮平铺、工程提示、`Auto-injected Business Context` 与常驻大目录面板。
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ClipboardEvent,
  type DragEvent,
} from 'react';
import { useTranslation } from 'react-i18next';
import {
  Check,
  ChevronDown,
  ChevronRight,
  CornerLeftUp,
  Folder,
  RotateCcw,
  SlidersHorizontal,
} from 'lucide-react';
import DialogShell from './DialogShell';
import EmployeeAvatar from './EmployeeAvatar';
import AttachmentStrip from '@/components/ui/AttachmentStrip';
import { useAttachments } from '@/hooks/useAttachments';
import { modKey } from '@/hooks/usePlatform';
import { browseDirectories } from '@/api/client';
import { useDataStore } from '@/stores/dataStore';
import type { DirectoryListing, SkillItem } from '@/types/api';
import { kernelLabel, resolveEmployeeColor } from './employeeMeta';
import type { EmployeePost } from '@/hooks/useEmployees';
import {
  agentReasonText,
  createSession,
  employeeFollowsMain,
  pickDefaultAgent,
  resolveEmployeeKernel,
  useAgentClients,
  type PendingLaunch,
} from '@/hooks/useAgentClients';
import { addRecentDirectory } from '@/utils/recentDirectories';
import { touchEmployeeMru } from '@/utils/employeeMru';
import { withTilde } from '@/components/sessionWorkbench/filePaths';
import PromptComposerBox, {
  extractClipboardFiles,
} from '@/components/sessionWorkbench/PromptComposerBox';

const DEFAULT_CWD = '~/.frago';

interface LaunchEmployeeDialogProps {
  /** 点的是哪个员工。null 表示这个窗没开着。 */
  post: EmployeePost | null;
  onClose: () => void;
  /** 点击顶栏「详情设置」直达该员工的详情设置宽浮窗。 */
  onOpenDetail?: (post: EmployeePost) => void;
  /** 会话建出后把 `PendingLaunch` 与第一句话交回宿主。 */
  onCreated: (launch: PendingLaunch, text: string) => void;
}

export default function LaunchEmployeeDialog({
  post,
  onClose,
  onOpenDetail,
  onCreated,
}: LaunchEmployeeDialogProps) {
  const { t } = useTranslation();
  const open = post !== null;

  const [agent, setAgent] = useState<string | null>(null);
  const [kernelMenuOpen, setKernelMenuOpen] = useState(false);
  const [cwd, setCwd] = useState(DEFAULT_CWD);
  const [cwdDrawerOpen, setCwdDrawerOpen] = useState(false);
  const [listing, setListing] = useState<DirectoryListing | null>(null);
  const [browseLoading, setBrowseLoading] = useState(false);
  const [filter, setFilter] = useState('');
  const [text, setText] = useState('');
  const [skills, setSkills] = useState<SkillItem[]>([]);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const browseSeq = useRef(0);
  const kernelWrapRef = useRef<HTMLDivElement | null>(null);

  const allSkills = useDataStore((s) => s.skills);
  const { images, documents, addFiles, removeImage, removeDocument, clear, count } =
    useAttachments();

  const addSkill = useCallback((skill: SkillItem) => {
    setSkills((prev) => (prev.some((s) => s.name === skill.name) ? prev : [...prev, skill]));
  }, []);
  const removeSkill = useCallback((name: string) => {
    setSkills((prev) => prev.filter((s) => s.name !== name));
  }, []);

  const clients = useAgentClients(open);
  const selectable = useMemo(() => clients.agents.filter((a) => a.selectable), [clients.agents]);

  const defaultAgentType = useMemo(() => {
    const own = resolveEmployeeKernel(post, clients.mainDefault, clients.fallbackDefault);
    if (own && clients.agents.some((a) => a.agent_type === own)) return own;
    return pickDefaultAgent(clients.agents, clients.fallbackDefault, clients.mainDefault);
  }, [post, clients.agents, clients.fallbackDefault, clients.mainDefault]);

  /**
   * 实际生效内核在渲染期实时派生：仅当用户本次手动点选别家时采信 `agent`，
   * 其余场景始终随最新 SWR `mainDefault` 与岗位绑定实时更新，避免旧缓存锁死。
   */
  const effectiveAgent = useMemo(() => {
    if (agent && selectable.some((a) => a.agent_type === agent)) return agent;
    if (post) {
      const own = resolveEmployeeKernel(post, clients.mainDefault, clients.fallbackDefault);
      if (own && selectable.some((a) => a.agent_type === own)) return own;
    }
    return pickDefaultAgent(clients.agents, clients.fallbackDefault, clients.mainDefault);
  }, [agent, selectable, post, clients.agents, clients.fallbackDefault, clients.mainDefault]);

  const chosen = useMemo(
    () => selectable.find((a) => a.agent_type === effectiveAgent) ?? null,
    [selectable, effectiveAgent]
  );

  useEffect(() => {
    if (!post) return;
    setAgent(null);
    setKernelMenuOpen(false);
    setCwd(post.cwd || DEFAULT_CWD);
    setCwdDrawerOpen(false);
    setListing(null);
    setFilter('');
    setText('');
    setSkills(
      (post.skills ?? []).map((name) => {
        const matched = allSkills.find((s) => s.name === name);
        return matched ?? { name, description: '', file_path: '' };
      })
    );
    setError(null);
    setCreating(false);
    clear();
  }, [post, clear, allSkills]);

  // 默认内核已并入上面的 `effectiveAgent` 渲染期计算，不再经由副作用回写 `agent` 锁死旧缓存。

  // 点击外部收起内核下拉菜单
  useEffect(() => {
    if (!kernelMenuOpen) return;
    const onDocDown = (e: MouseEvent) => {
      const target = e.target as Node | null;
      if (kernelWrapRef.current && target && !kernelWrapRef.current.contains(target)) {
        setKernelMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocDown);
    return () => document.removeEventListener('mousedown', onDocDown);
  }, [kernelMenuOpen]);

  const openFolder = async (path: string) => {
    const seq = ++browseSeq.current;
    setBrowseLoading(true);
    try {
      const next = await browseDirectories(path);
      if (seq !== browseSeq.current) return;
      setListing(next);
      setFilter('');
      setCwd(next.path);
    } catch {
      if (seq === browseSeq.current) setListing(null);
    } finally {
      if (seq === browseSeq.current) setBrowseLoading(false);
    }
  };

  const toggleCwdDrawer = () => {
    const next = !cwdDrawerOpen;
    setCwdDrawerOpen(next);
    if (next) void openFolder(cwd.trim() || post?.cwd || DEFAULT_CWD);
  };

  const visibleEntries = useMemo(() => {
    const entries = listing?.entries ?? [];
    const needle = filter.trim().toLowerCase();
    return needle ? entries.filter((e) => e.name.toLowerCase().includes(needle)) : entries;
  }, [listing, filter]);

  const defaultSkillCount = post?.skills?.length ?? 0;
  const canSubmit =
    !creating &&
    !!chosen &&
    (text.trim().length > 0 || count > 0 || skills.length > defaultSkillCount);

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    const files = e.dataTransfer?.files;
    if (!files || files.length === 0) return;
    e.preventDefault();
    void addFiles(files);
  };

  const handleContainerPaste = (e: ClipboardEvent<HTMLDivElement>) => {
    if (e.defaultPrevented) return;
    const extracted = extractClipboardFiles(e.clipboardData);
    if (extracted.length === 0) return;
    e.preventDefault();
    void addFiles(e.clipboardData?.files?.length ? e.clipboardData.files : extracted);
  };

  const handleCreate = async () => {
    if (!post || !chosen || !canSubmit) return;
    setError(null);
    setCreating(true);

    try {
      const first = text.trim();
      const launch = await createSession({
        agent: chosen.agent_type,
        cwd: cwd.trim(),
        text: first,
        images: images.map((im) => im.dataUrl),
        documents: documents.map((d) => ({ name: d.name, data: d.dataUrl })),
        skills: skills.map((s) => s.name),
        employee: post.member_post_id,
      });
      touchEmployeeMru(post.member_post_id);
      if (cwd.trim()) addRecentDirectory(cwd.trim());

      onCreated(
        {
          ...launch,
          employee_id: post.member_post_id,
          employee_title: post.title,
          employee_color: resolveEmployeeColor(post.color, post.member_post_id),
        },
        first
      );
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : t('employees.launch.createFailedPlain'));
      setCreating(false);
    }
  };

  if (!post) return null;

  const isDefaultBlocked = Boolean(clients.mainDefault?.blocked && employeeFollowsMain(post));
  const isTempSwitch = Boolean(chosen && defaultAgentType && chosen.agent_type !== defaultAgentType);
  const currentKernelDisplay =
    chosen?.display_name ??
    (effectiveAgent ? kernelLabel(effectiveAgent) : t('employees.launch.kernelProbing'));
  const displayCwd = withTilde(cwd.trim() || post.cwd || DEFAULT_CWD);

  return (
    <DialogShell
      title={t('employees.launch.title', { name: post.title })}
      onClose={onClose}
      closable={!creating}
      frameClassName="emp-launch-win"
      bodyClassName="emp-launch-body"
      testId="launch-employee-dialog"
      headerLeft={
        <>
          <EmployeeAvatar
            employeeId={post.member_post_id}
            avatar={post.avatar_resolved}
            size={24}
            testId="launch-modal-avatar"
            ariaLabel={post.title}
          />
          <h3 className="ui-modal-title">{t('employees.launch.title', { name: post.title })}</h3>
        </>
      }
      headerRight={
        onOpenDetail ? (
          <button
            type="button"
            className="emp-launch-settings"
            data-testid="launch-detail-settings-btn"
            title={t('employees.sessions.editPost')}
            onClick={() => {
              onClose();
              onOpenDetail(post);
            }}
          >
            <SlidersHorizontal size={13} strokeWidth={1.7} />
            <span>详情设置</span>
          </button>
        ) : null
      }
    >
      <div
        className="flex flex-col gap-3"
        onDragOver={(e) => e.preventDefault()}
        onDrop={handleDrop}
        onPaste={handleContainerPaste}
      >
        {/* 视觉绝对重心：干净宽敞的任务输入区 */}
        <PromptComposerBox
          text={text}
          onChangeText={setText}
          skills={skills}
          onAddSkill={addSkill}
          onRemoveSkill={removeSkill}
          onAddFiles={addFiles}
          attachCount={count}
          canSubmit={canSubmit}
          submitting={creating}
          onSubmit={handleCreate}
          onCancel={onClose}
          autoFocus
          disabled={creating}
          placeholder={t('employees.launch.firstMessagePlaceholder', { name: post.title })}
          idPrefix="employee-launch"
          textareaId="employee-launch-text"
          minLines={4}
          maxLines={9}
          menuPlacement="above"
          attachmentSlot={
            <AttachmentStrip
              images={images}
              documents={documents}
              onRemoveImage={removeImage}
              onRemoveDocument={removeDocument}
              idPrefix="employee-launch"
            />
          }
          attachButtonLabel={t('employees.launch.attach')}
          rightActionsSlot={
            <div className="flex items-center gap-2">
              <button
                type="button"
                className="h-7 rounded-[7px] px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
                onClick={onClose}
                disabled={creating}
              >
                {t('common.cancel')}
              </button>
              <span className="mr-0.5 font-mono text-[11px] text-text-dim">{modKey}↵</span>
            </div>
          }
          submitTestId="employee-start-session"
          submitLabel={t('employees.launch.start')}
        />

        {/* 底部单行极轻次级参数条（默认收起细节、按需临时覆盖） */}
        <div className="emp-launch-params" data-testid="launch-slim-params">
          {/* 本次内核紧凑下拉 */}
          <div className="emp-launch-kwrap" ref={kernelWrapRef}>
            <button
              type="button"
              className={`emp-launch-pill ${kernelMenuOpen ? 'on' : ''} ${
                isDefaultBlocked && !isTempSwitch ? 'is-warn' : ''
              }`}
              data-testid="launch-kernel-trigger"
              aria-expanded={kernelMenuOpen}
              aria-haspopup="listbox"
              disabled={creating || (clients.loading && !clients.agents.length)}
              onClick={() => setKernelMenuOpen((v) => !v)}
            >
              <span className="kdot" />
              <span className="klbl">{currentKernelDisplay}</span>
              {isTempSwitch ? <span className="ktag">本次覆盖</span> : null}
              <ChevronDown size={12.5} strokeWidth={1.7} />
            </button>

            {kernelMenuOpen ? (
              <div
                className="emp-launch-kmenu"
                role="listbox"
                aria-label={t('employees.launch.kernelLabel')}
                data-testid="launch-kernel-menu"
              >
                <div className="emp-launch-kmenu-hd">本次会话内核（临时覆盖）</div>
                {clients.agents.map((c) => {
                  const selected = c.agent_type === effectiveAgent;
                  return (
                    <button
                      key={c.agent_type}
                      type="button"
                      role="option"
                      aria-selected={selected}
                      disabled={!c.selectable}
                      data-testid={`employee-kernel-${c.agent_type}`}
                      className={`emp-launch-kopt ${selected ? 'on' : ''}`}
                      onClick={() => {
                        setAgent(c.agent_type);
                        setKernelMenuOpen(false);
                      }}
                    >
                      <span className="kdot" />
                      <span className="kn">{c.display_name}</span>
                      {!c.selectable ? (
                        <span className="kmeta">{agentReasonText(c.reason) || '不可用'}</span>
                      ) : selected ? (
                        <Check size={13} strokeWidth={2.2} style={{ color: 'var(--accent-primary)' }} />
                      ) : null}
                    </button>
                  );
                })}
              </div>
            ) : null}
          </div>

          {/* 工作目录紧凑路径胶囊 */}
          <button
            type="button"
            className={`emp-launch-pill emp-launch-cwd-pill ${cwdDrawerOpen ? 'on' : ''}`}
            data-testid="employee-toggle-browse-dirs"
            aria-expanded={cwdDrawerOpen}
            disabled={creating}
            title={displayCwd}
            onClick={toggleCwdDrawer}
          >
            <Folder size={12.5} strokeWidth={1.7} />
            <span className="path">{displayCwd}</span>
            <ChevronDown size={12} strokeWidth={1.7} />
          </button>

          {isTempSwitch && defaultAgentType ? (
            <button
              type="button"
              className="emp-launch-restore"
              data-testid="launch-emp-revert-default"
              onClick={() => setAgent(null)}
            >
              <RotateCcw size={11.5} strokeWidth={1.8} />
              恢复默认 ({kernelLabel(defaultAgentType)})
            </button>
          ) : null}
        </div>

        {/* 默认内核异常时的极简出口提示 */}
        {isDefaultBlocked && clients.mainDefault ? (
          <div
            data-testid="launch-emp-default-unavailable"
            className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-[8px] border border-accent-warning-border bg-accent-warning-10 px-2.5 py-1.5 text-[12px] text-text-secondary"
          >
            <span>
              {t('workbench.newSession.defaultUnavailable', {
                name: kernelLabel(clients.mainDefault.agent_kernel),
                reason: agentReasonText(clients.mainDefault.block_reason),
              })}
            </span>
            <a
              href="#/settings?tab=general"
              className="font-medium text-accent-primary hover:underline"
            >
              {t('workbench.newSession.gotoSettings')}
            </a>
          </div>
        ) : null}

        {/* 按需展开的工作目录抽屉 */}
        {cwdDrawerOpen ? (
          <div className="emp-launch-cwd-drawer" data-testid="launch-cwd-drawer">
            <div className="flex items-center gap-2">
              <Folder size={13} className="shrink-0 text-text-muted" />
              <input
                id="employee-launch-cwd"
                type="text"
                className="sinput mono min-w-0 flex-1"
                value={cwd}
                onChange={(e) => setCwd(e.target.value)}
                placeholder={t('employees.launch.cwdPlaceholder')}
                spellCheck={false}
                disabled={creating}
              />
            </div>

            <div className="flex items-center gap-2">
              <button
                type="button"
                data-testid="employee-browse-up"
                disabled={!listing?.parent || browseLoading}
                onClick={() => listing?.parent && void openFolder(listing.parent)}
                title={t('workbench.newSession.cwdUp')}
                aria-label={t('workbench.newSession.cwdUp')}
                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[7px] border border-border-color bg-bg-primary px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
              >
                <CornerLeftUp size={13} strokeWidth={1.5} />
                <span>{t('workbench.newSession.cwdUp')}</span>
              </button>
              <input
                type="text"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder={t('workbench.newSession.cwdFilter')}
                data-testid="employee-browse-filter"
                className="h-7 min-w-0 flex-1 rounded-[7px] border border-border-color bg-bg-primary px-2.5 text-[12px] text-text-primary outline-none focus:border-[var(--sel-border)]"
              />
            </div>

            <div
              className="flex max-h-40 flex-col divide-y divide-border-color overflow-y-auto rounded-[8px] border border-border-color bg-bg-primary"
              data-testid="employee-browse-list"
            >
              {browseLoading && !listing ? (
                <p className="px-3 py-2 text-[12px] text-text-muted">
                  {t('workbench.newSession.cwdLoading')}
                </p>
              ) : visibleEntries.length ? (
                visibleEntries.map((e) => (
                  <button
                    key={e.path}
                    type="button"
                    onClick={() => void openFolder(e.path)}
                    title={e.path}
                    className="flex h-7 w-full shrink-0 items-center gap-2 px-2.5 text-left font-mono text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
                  >
                    <Folder size={12.5} className="shrink-0 text-text-muted" />
                    <span className="min-w-0 flex-1 truncate">{e.name}</span>
                    <ChevronRight size={12} className="shrink-0 text-text-dim" />
                  </button>
                ))
              ) : (
                <p className="px-3 py-2 text-center text-[12px] text-text-muted">
                  {t('workbench.newSession.cwdEmpty')}
                </p>
              )}
            </div>
          </div>
        ) : null}

        {clients.error ? (
          <p className="break-words text-[12px] text-accent-error">{clients.error}</p>
        ) : null}

        {error ? (
          <p className="break-words rounded-[8px] bg-accent-error-10 px-3 py-2 text-[12px] text-accent-error">
            {t('employees.launch.createFailed', { reason: error })}
          </p>
        ) : null}
      </div>
    </DialogShell>
  );
}
