/**
 * 事务清单——`frago todo` 里那些事务，界面上第一次看得见。
 *
 * 这些事务不走配方，也不进任何数据库，就是 `~/.frago/todo/` 下的一堆 JSON 文件，
 * 所以它进不了配方那套展示体系，只能自己开一页。
 *
 * 顺序照搬服务端（分类名次在前，同分类里优先级高的在前，再按早建的在前），跟 `frago todo list` 一模一样
 * ——人在命令行看到的第一条和在这里看到的第一条必须是同一件，否则两边对不上账。
 *
 * 一次把全部事务拉回来，筛选在本地做。事务总共几十件，一次拉完的代价可以忽略，
 * 换来的是点筛选条不用等网络，而且「还没了结的」（待办 + 在做）这种跨档位的筛法
 * 才做得出来——服务端那边一次只认一档。
 */

import { Fragment, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import PageHeader from '@/components/layout/PageHeader';
import { ListChecks, Loader2, Plus, RefreshCw, Search, Tags, X } from 'lucide-react';
import * as api from '@/api';
import type { TodoItem, TodoListResponse } from '@/api';
import { usePageStore } from '@/stores/pageStore';
import { useAutoRefresh } from '@/hooks/useAutoRefresh';
import EmptyState from '@/components/ui/EmptyState';
import InlineMarkdown from '@/components/ui/InlineMarkdown';
import TodoDetail from './TodoDetail';
import TodoCategoryEditor from './TodoCategoryEditor';
import TodoStatusIcon from './TodoStatusIcon';
import {
  STATUS_FILTERS,
  UNCATEGORIZED,
  countFor,
  countStatuses,
  effectiveCategory,
  formatRowDate,
  groupTodos,
  matchesCategory,
  matchesFilter,
  type CategoryFilter,
  type StatusFilter,
} from './todoMeta';
import './todos-overrides.css';

/** 隔多久自己去取一次。事务是人在另一头手动改的，秒级刷新没有意义。 */
const REFRESH_MS = 20_000;
const OVERDUE_DAYS_MS = 14 * 24 * 60 * 60 * 1000;

export function getTodoAttentionKind(todo: TodoItem, now: Date = new Date()): 'blocked' | 'overdue' | null {
  if (todo.status === 'done' || todo.status === 'dropped') return null;
  if ((todo.status as string) === 'blocked') return 'blocked';
  const lowerTags = todo.tags.map((tag) => tag.toLowerCase());
  if (lowerTags.some((tag) => tag === 'blocked' || tag === '阻塞' || tag === 'waiting' || tag === 'stalled')) {
    return 'blocked';
  }
  if (lowerTags.some((tag) => tag === 'overdue' || tag === '逾期')) {
    return 'overdue';
  }
  if (todo.priority === 'high') {
    const rawDate = todo.updated || todo.created;
    const ts = rawDate ? Date.parse(rawDate) : Number.NaN;
    if (Number.isFinite(ts) && now.getTime() - ts > OVERDUE_DAYS_MS) {
      return 'overdue';
    }
  }
  return null;
}

interface TodoRowProps {
  todo: TodoItem;
  selected: boolean;
  attentionKind: 'blocked' | 'overdue' | null;
  onClick: () => void;
  onQuickFix: () => void;
}

/**
 * 清单里的一行，压成两行字。
 *
 * 常规状态与优先级保持克制中性灰；仅对阻塞或逾期的未了结任务亮琥珀色告警并提供快捷处理入口。
 */
function TodoRow({ todo, selected, attentionKind, onClick, onQuickFix }: TodoRowProps) {
  const { t, i18n } = useTranslation();
  const isZh = i18n.language?.startsWith('zh');
  const line = todo.summary || todo.context || '';
  const tags = todo.tags.slice(0, 3);
  const doing = todo.status === 'doing';
  const hasSession = todo.sessions.length > 0;

  return (
    <div
      role="button"
      tabIndex={0}
      className={`td-row tdp-row tdp-row--${todo.status} ${selected ? 'td-row--selected' : ''} ${
        attentionKind ? 'tdp-row--blocked' : ''
      }`}
      onClick={onClick}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onClick();
        }
      }}
      aria-current={selected ? 'true' : undefined}
      data-testid={`todo-row-${todo.id}`}
    >
      {/* 在做的那条右端已经写了「Doing」，圆圈就不再给读屏念一遍。 */}
      <TodoStatusIcon status={todo.status} decorative={doing} />
      <span className="td-row-title">{todo.title}</span>
      <span className="tdp-row-meta">
        {attentionKind && (
          <span className="tdp-blocked-pill" data-testid={`todo-attention-${todo.id}`}>
            {attentionKind === 'blocked'
              ? t('todos.blockedTag', { defaultValue: isZh ? '阻塞' : 'Blocked' })
              : t('todos.overdueTag', { defaultValue: isZh ? '逾期' : 'Overdue' })}
          </span>
        )}
        {attentionKind && (
          <button
            type="button"
            className="fix-btn warn"
            data-testid={`todo-fix-${todo.id}`}
            onClick={(e) => {
              e.stopPropagation();
              onQuickFix();
            }}
          >
            {hasSession
              ? t('todos.resumeSession', { defaultValue: isZh ? '唤醒会话' : 'Resume' })
              : t('todos.unblockAction', { defaultValue: isZh ? '查看处理' : 'Unblock' })}
          </button>
        )}
        {doing && (
          <span className="tdp-row-doing">
            <span className="tdp-doing-dot" aria-hidden="true" />
            {t('todos.status.doing')}
          </span>
        )}
        {todo.steps.length > 0 && <span>{t('todos.stepCount', { count: todo.steps.length })}</span>}
        <span>{formatRowDate(todo.created)}</span>
      </span>
      {(line || tags.length > 0) && (
        <span className="tdp-row-sub">
          <InlineMarkdown content={line} />
          {tags.length > 0 && (
            <span className="tdp-row-tags">
              {tags.map((tag) => (
                <span key={tag} className="tdp-tag">
                  {tag}
                </span>
              ))}
            </span>
          )}
        </span>
      )}
    </div>
  );
}

export default function TodoPage({ compactInV2 = false }: { compactInV2?: boolean } = {}) {
  const { t } = useTranslation();
  const currentTodoId = usePageStore((s) => s.currentTodoId);
  const switchPage = usePageStore((s) => s.switchPage);
  const setWorkbenchSessionId = usePageStore((s) => s.setWorkbenchSessionId);

  const [body, setBody] = useState<TodoListResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [filter, setFilter] = useState<StatusFilter>('active');
  const [categoryFilter, setCategoryFilter] = useState<CategoryFilter>('all');
  const [search, setSearch] = useState('');
  const [editingCategories, setEditingCategories] = useState(false);

  // 「添一件」那一路。人只填 draft 这一句话，标题、背景、完成判据由 agent 补——所以
  // 这里没有表单，只有一个输入框和一次等待。
  const [composerOpen, setComposerOpen] = useState(false);
  const [draft, setDraft] = useState('');
  const [composing, setComposing] = useState(false);
  const [composeError, setComposeError] = useState<string | null>(null);
  const [composed, setComposed] = useState<api.TodoComposeResponse | null>(null);

  const { refresh } = useAutoRefresh(
    async () => {
      setRefreshing(true);
      try {
        setBody(await api.getTodos());
        setError(null);
      } catch (e) {
        // 取不到就说取不到，NEVER 拿上一份旧清单顶着：一份停在半小时前的待办
        // 看起来和刚取回的一模一样，人会照着它做判断。
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setRefreshing(false);
      }
    },
    { intervalMs: REFRESH_MS }
  );

  // 用 useMemo 兜住空清单：`?? []` 每次渲染都会造一个新数组，下面那个 useMemo 就
  // 等于没缓存，每次渲染重筛一遍。
  const todos = useMemo(() => body?.todos ?? [], [body]);
  const categories = useMemo(() => body?.categories ?? [], [body]);

  // 分类筛选若指着一个刚被删掉的分类，退回「全部」——否则人看到一张空清单，筛选条上
  // 却没有一个按钮是亮的，找不到是谁把事务藏起来了。
  const activeCategory =
    categoryFilter === 'all' || categoryFilter === UNCATEGORIZED || categories.some((c) => c.id === categoryFilter)
      ? categoryFilter
      : 'all';

  // 状态那排的计数只按分类筛过，分类那排的计数只按状态筛过：各自点来点去，自己那排的数不跳。
  const inCategory = useMemo(
    () => todos.filter((todo) => matchesCategory(todo.category, activeCategory, categories)),
    [todos, activeCategory, categories]
  );
  const counts = useMemo(() => countStatuses(inCategory), [inCategory]);
  const openCount = useMemo(
    () => todos.filter((todo) => todo.status === 'todo' || todo.status === 'doing').length,
    [todos]
  );
  const categoryCounts = useMemo(() => {
    const out: Record<string, number> = { all: 0, [UNCATEGORIZED]: 0 };
    for (const todo of todos) {
      if (!matchesFilter(todo.status, filter)) continue;
      const key = effectiveCategory(todo.category, categories) ?? UNCATEGORIZED;
      out[key] = (out[key] ?? 0) + 1;
      out.all += 1;
    }
    return out;
  }, [todos, filter, categories]);
  // 分类清单编辑器里「删之前说清影响几件」用的是原始引用数，含已删分类的 id。
  const usage = useMemo(() => {
    const out: Record<string, number> = {};
    for (const todo of todos) if (todo.category) out[todo.category] = (out[todo.category] ?? 0) + 1;
    return out;
  }, [todos]);

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    return inCategory.filter((todo) => {
      if (!matchesFilter(todo.status, filter)) return false;
      if (!q) return true;
      return [todo.title, todo.summary ?? '', todo.context ?? '', todo.id, ...todo.tags]
        .join(' ')
        .toLowerCase()
        .includes(q);
    });
  }, [inCategory, filter, search]);

  // 分类变化处切组、组内优先级变化处切段，都只切不排：服务端给的顺序原样保留。
  const groups = useMemo(
    () => groupTodos(visible, categories, t('todos.category.none')),
    [visible, categories, t]
  );

  /**
   * 把那句话交给 agent，等它把事务建出来。
   *
   * 建完就跳到那条上：人写完一句话之后想看的是"它替我写成了什么样"，而不是回到
   * 一份多了一行的清单里自己找。agent 的说法留在输入区上方——它可能没有新建，而是
   * 按规矩把这句话追加到了已有的那条上，那种时候人必须看得见。
   */
  const submitDraft = async () => {
    const text = draft.trim();
    if (!text || composing) return;

    setComposing(true);
    setComposeError(null);
    setComposed(null);
    try {
      const result = await api.composeTodo(text);
      setComposed(result);
      setDraft('');
      await refresh();
      if (result.todo_id) switchPage('todo_detail', result.todo_id);
    } catch (e) {
      setComposeError(e instanceof Error ? e.message : String(e));
    } finally {
      setComposing(false);
    }
  };

  // 深链进来时，地址里那件可能正好被当前这一档筛掉了。以清单里找得到的为准，找
  // 不到就等下一次取回——事务全在一份清单里，不必为一件再跑一趟。
  const selected = currentTodoId ? todos.find((todo) => todo.id === currentTodoId) ?? null : null;
  const missing = Boolean(currentTodoId) && body !== null && selected === null;

  return (
    <div className="td-page tdp tdp--todos">
      {/* 主次从右往左排：刷新会自己跑，只留图标；分类是偶尔的管理动作；添一件是这页的主动作，最右最实。
          计数数的是全部未完成（待办 + 进行中），不跟着下面的筛选走。 */}
      <PageHeader
        compact={compactInV2}
        compactLabel={compactInV2 ? t('osV2.spaces.todoList') : undefined}
        title={t('todos.title')}
        meta={body ? t('todos.headerMeta', { count: openCount }) : undefined}
        secondary={
          <>
            <button
              type="button"
              className="page-header-btn page-header-btn--icon page-header-btn--ghost"
              onClick={refresh}
              disabled={refreshing}
              title={t('common.refresh')}
              aria-label={t('common.refresh')}
            >
              <RefreshCw size={14} className={refreshing ? 'animate-spin' : ''} />
            </button>
            <button
              type="button"
              className={`page-header-btn ${editingCategories ? 'page-header-btn--pressed' : ''}`}
              onClick={() => setEditingCategories((open) => !open)}
              aria-expanded={editingCategories}
              disabled={body === null}
            >
              <Tags size={14} />
              {t('todos.category.edit')}
            </button>
          </>
        }
        primary={{
          label: t('todos.compose.button'),
          icon: composerOpen ? <X size={14} /> : <Plus size={14} />,
          onClick: () => setComposerOpen((open) => !open),
          pressed: composerOpen,
        }}
      />

      {composerOpen && (
        <div className="td-composer">
          <textarea
            autoFocus
            className="td-composer-input"
            rows={3}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              // 事务描述常常要换行，所以回车留给换行，提交走 Cmd/Ctrl+Enter。
              if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                e.preventDefault();
                void submitDraft();
              }
            }}
            placeholder={t('todos.compose.placeholder')}
            disabled={composing}
            aria-label={t('todos.compose.button')}
          />
          <div className="td-composer-foot">
            <span className="td-composer-hint">{t('todos.compose.hint')}</span>
            <button
              type="button"
              className="td-composer-submit"
              onClick={() => void submitDraft()}
              disabled={composing || draft.trim() === ''}
            >
              {composing && <Loader2 size={14} className="animate-spin" />}
              {composing ? t('todos.compose.working') : t('todos.compose.submit')}
            </button>
          </div>

          {composeError && <div className="td-error">{t('todos.compose.failed', { message: composeError })}</div>}

          {composed && (
            <div className="td-composer-result">
              <p className="td-composer-verdict">
                {composed.todo_id
                  ? t(composed.created ? 'todos.compose.created' : 'todos.compose.appended', {
                      id: composed.todo_id,
                    })
                  : t('todos.compose.nothingCreated')}
              </p>
              {/* 它替人敲了什么，得摆在明面上——看不见执行了什么的按钮，没人敢按第二次。 */}
              {composed.command && (
                <code className="td-composer-command">{composed.command.join(' ')}</code>
              )}
              {composed.message && <p className="td-composer-message">{composed.message}</p>}
            </div>
          )}
        </div>
      )}

      {editingCategories && body !== null && (
        <TodoCategoryEditor
          categories={categories}
          usage={usage}
          onCancel={() => setEditingCategories(false)}
          onSaved={() => {
            setEditingCategories(false);
            void refresh();
          }}
        />
      )}

      {/* 两排筛选长得不一样，是因为它们回答的问题不一样：上面是互斥的「进行到哪」，
          用分段控件；下面是「属于哪一摊」，用轻量的文字胶囊，前面挂上名字。 */}
      <div className="td-toolbar tdp-toolbar">
        <div className="ui-seg-group tdp-seg-group" role="group" aria-label={t('todos.detail.status')}>
          {STATUS_FILTERS.map((name) => (
            <button
              key={name}
              type="button"
              className={`ui-seg-pill ${filter === name ? 'ui-seg-pill--active' : ''}`}
              onClick={() => setFilter(name)}
              aria-pressed={filter === name}
            >
              {t(`todos.filter.${name}`)}
              <span className="ui-seg-count">{countFor(name, counts)}</span>
            </button>
          ))}
        </div>
        <div className="ui-search-box td-search">
          <Search size={16} className="ui-search-box-icon" />
          <input
            type="text"
            placeholder={t('todos.searchPlaceholder')}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            aria-label={t('todos.searchPlaceholder')}
          />
          {search && (
            <button
              type="button"
              className="ui-search-box-clear"
              onClick={() => setSearch('')}
              aria-label={t('common.clear')}
            >
              <X size={14} />
            </button>
          )}
        </div>
      </div>

      {/* 分类是次一级的过滤：没有互斥的「档位」要选，只是换个摊子看。所以它不用分段
          控件，用一排安静的文字胶囊，前面挂一个名字，和上面那排拉开距离。 */}
      <div className="tdp-catbar">
        <span className="tdp-catbar-label" aria-hidden="true">
          {t('todos.category.label')}
        </span>
        <div className="td-filters tdp-categories" role="group" aria-label={t('todos.category.label')}>
          {['all', ...categories.map((c) => c.id), UNCATEGORIZED].map((id) => (
            <button
              key={id}
              type="button"
              className={`tdp-cat-pill ${activeCategory === id ? 'tdp-cat-pill--active' : ''}`}
              onClick={() => setCategoryFilter(id)}
              aria-pressed={activeCategory === id}
            >
              {id === 'all'
                ? t('todos.category.all')
                : id === UNCATEGORIZED
                  ? t('todos.category.none')
                  : categories.find((c) => c.id === id)?.name}
              <span className="tdp-cat-count">{categoryCounts[id] ?? 0}</span>
            </button>
          ))}
        </div>
      </div>

      {error &&<div className="td-error">{t('todos.loadFailed', { message: error })}</div>}
      {missing && <div className="td-error">{t('todos.notFound', { id: currentTodoId })}</div>}

      <div className="td-split">
        <div className="td-list-pane">
          {body === null && !error ? (
            <div className="td-hint">{t('common.loading')}</div>
          ) : visible.length === 0 ? (
            <EmptyState
              Icon={ListChecks}
              title={t('todos.empty')}
              description={t('todos.emptyDesc')}
            />
          ) : (
            groups.map((group, index) => (
              <Fragment key={`${group.id}-${index}`}>
                <div className="tdp-group-head">
                  <span className="tdp-group-name">{group.name}</span>
                  <span className="tdp-group-count">{group.count}</span>
                </div>
                {group.sections.map((section, sectionIndex) => (
                  <Fragment key={`${section.priority}-${sectionIndex}`}>
                    {/* 优先级只在这里说一次。从前是 11px 全大写灰字，和「事业 44」那种 13px
                        分组名混在同一股流里，层级只能靠大小写去猜；现在给它一枚正经的分组
                        标签：一小片带底色的胶囊，数字收在里面，后面拖一条发丝线到行尾。
                        告警橙只给高优先级这一档，全页别处不再出现。 */}
                    <div className={`tdp-pri-head tdp-pri-head--${section.priority}`}>
                      <span className="tdp-pri-label">
                        {t(`todos.section.${section.priority}`)}
                        <span className="tdp-pri-count">{section.todos.length}</span>
                      </span>
                      <span className="tdp-pri-rule" aria-hidden="true" />
                    </div>
                    {section.todos.map((todo) => {
                      const attentionKind = getTodoAttentionKind(todo);
                      return (
                        <TodoRow
                          key={todo.id}
                          todo={todo}
                          selected={todo.id === currentTodoId}
                          attentionKind={attentionKind}
                          onClick={() =>
                            todo.id === currentTodoId
                              ? switchPage('todos')
                              : switchPage('todo_detail', todo.id)
                          }
                          onQuickFix={() => {
                            if (todo.sessions.length > 0) {
                              setWorkbenchSessionId(todo.sessions[todo.sessions.length - 1]);
                              switchPage('session_workbench');
                            } else {
                              switchPage('todo_detail', todo.id);
                            }
                          }}
                        />
                      );
                    })}
                  </Fragment>
                ))}
              </Fragment>
            ))
          )}
        </div>

        {selected && (
          <div className="td-detail-pane">
            {/* 按 id 认人：换一件事务时整块重建，上一件填了一半的弃置理由不会跟着过来。 */}
            <TodoDetail
              key={selected.id}
              todo={selected}
              categories={categories}
              onClose={() => switchPage('todos')}
              onDropped={() => void refresh()}
            />
          </div>
        )}
      </div>
    </div>
  );
}
