/**
 * Sidebar — 左侧常驻导航栏。
 *
 * **它不再是浮层。** 从前这根栏收窄成 52px 浮在内容上方，鼠标一碰就向右膨胀到 204px
 * 盖住正文。那个交互有两个毛病：鼠标只是路过就会展开，以及展开的那一片挡着的正是人
 * 正在读的东西。现在它是一根实体栏，占自己的位置，宽窄由人自己说了算，并且记住选择。
 *
 * **收起时靠 title 属性给名字，不靠悬停展开整根栏。** 认图标的成本由 tooltip 承担，
 * 不该由整块版面的位移来承担。
 *
 * **选中态是中性填充，不是品牌色。** 品牌绿在整个界面上只出现在四个位置：主动作按钮、
 * 焦点环、「在跑」这一档活跃状态、发送键。拿它标「你在哪一页」的话，一进页面就有一块
 * 绿常亮着，真正需要被看见的东西反而没有地方可去。
 *
 * **底部装的是「我还剩多少」，不是设置。** 从前这里挂着一颗叫「外观与状态」的按钮，
 * 点开是一个浮层，里面两行：深浅色切换，和一行写着「引擎 · 空闲」的状态。后者说的是
 * 服务端有没有报出 CPU 数字——这件事对着屏幕的人既看不懂也用不上，去掉了。深浅色不再
 * 藏在浮层里：两颗图标直接平铺在栏底，点哪颗就是哪档，少一次点击。
 *
 * 腾出来的位置给了额度：「Usage」三行（名称 · 细条 · 百分比）报本机 Claude Code 的订阅
 * 用量；下面一行图标依次是环境检查、tmux、用量月历，最右是深浅切换——都是「我还剩多少、
 * 这台机器齐不齐」，与顶上的 logo 分居这根栏的两头。
 *
 * **菜单名走 i18n，与各页标题同名。** 中文界面下侧栏写「定时任务」，点进去页头也是
 * 「定时任务」；手机底栏复用同一份清单，跟着一起变。
 */

import { useCallback, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  AppWindow,
  Briefcase,
  MessageSquare,
  Monitor,
  LayoutGrid,
  Database,
  File as FileIcon,
  Folder,
  FolderTree,
  ListChecks,
  ScreenShare,
  Settings,
  PanelLeft,
  Clock,
  Gauge,
  Loader2,
  Moon,
  Sparkles,
  Sun,
  Terminal,
  X,
} from 'lucide-react';
import { useAppStore, type PageType } from '@/stores/appStore';
import { usePageStore } from '@/stores/pageStore';
import { useUiVersionStore } from '@/stores/uiVersionStore';
import { splitRecipeAppId, useRecipeAppPins } from '@/stores/recipeAppPins';
import { filePinLabel, useFilePins } from '@/stores/filePins';
import { useClaudeUsage } from '@/hooks/useClaudeUsage';
import { useDisabledHarnesses } from '@/hooks/useAgentClients';
import { isHarnessDisabled } from '@/ontology/readonlyProjection';
import { useTmuxSessionCount } from '@/hooks/useTmuxSessions';
import { countAttention, useEnvironment, useEnvironmentUpgrade } from '@/hooks/useEnvironment';
import TmuxSessionsModal from './TmuxSessionsModal';
import EnvironmentModal from './EnvironmentModal';
import AutoUpdateRailCard from './AutoUpdateRailCard';
import type { ClaudeUsageBucket } from '@/types/api';

export interface RailItem {
  id: PageType;
  /** 菜单名的 i18n 键，取出来的字与这一页的页标题同名。 */
  labelKey: string;
  icon: React.ReactNode;
}

/** 图标尺寸与线宽全局只有这一处。16px / 1.5 是整套界面的默认。 */
const ICON = { size: 16, strokeWidth: 1.5 } as const;

/* 七项都写那件东西的正常叫法，首字母大写，与页标题同名。settings 从前写的是 config
   （「配置文件」的意思），跟同一栏里的其余几项不在一个语域，已改。收起时按钮只剩图标，
   tooltip 就是它唯一的名字，所以 title 也取同一个字。

   它现在跟在 data 后面，跟其余四项排在同一串里。从前它被一根 flex 撑杆推到栏底，
   独自占着底部那一档；底部现在装的是额度，那是另一件事，设置回到它本来的位置上。 */
export const NAV_ITEMS: RailItem[] = [
  // 会话只有一个入口。`session_workbench` 是内部页面代号，导航上一律叫 Sessions。
  { id: 'session_workbench', labelKey: 'sidebar.nav.sessions', icon: <MessageSquare {...ICON} /> },
  // 虚拟桌面：agent_os 的常驻舞台，紧跟 Sessions 下方。
  { id: 'desktop', labelKey: 'sidebar.nav.desktop', icon: <Monitor {...ICON} /> },
  // 员工：这台机器上的岗位编制，点卡片起一场带着业务语境的新会话。
  // 图标用 Briefcase，与远程协助（ScreenShare）一眼区分。
  { id: 'employees', labelKey: 'sidebar.nav.employees', icon: <Briefcase {...ICON} /> },
  { id: 'recipes', labelKey: 'sidebar.nav.recipes', icon: <LayoutGrid {...ICON} /> },
  // 事务清单：`frago todo` 的待办不走配方，只能自己开一页，所以它在导航上自成一项。
  { id: 'todos', labelKey: 'sidebar.nav.todos', icon: <ListChecks {...ICON} /> },
  // 定时任务：`frago schedule` 由服务端的调度器执行，跟事务一样不走配方，自成一项。
  { id: 'schedules', labelKey: 'sidebar.nav.schedules', icon: <Clock {...ICON} /> },
  // 数据仓库：~/.frago 备份到用户自己的私有仓库。
  { id: 'data_repo', labelKey: 'sidebar.nav.data', icon: <Database {...ICON} /> },
  // 文件：本机的目录树，左边列右边看。它跟数据仓库都是「这台机器上的东西」，挨着排。
  { id: 'files', labelKey: 'sidebar.nav.files', icon: <FolderTree {...ICON} /> },
  // 远程协助：用 10 位协助码手把手帮对方操作 Frago（主路由 #/assist），置于次级工具位。
  { id: 'vibe_teaming', labelKey: 'sidebar.nav.teams', icon: <ScreenShare {...ICON} /> },
  { id: 'settings', labelKey: 'sidebar.nav.settings', icon: <Settings {...ICON} /> },
];

export function isNavItemActive(id: PageType, currentPage: PageType): boolean {
  if (id === 'session_workbench') return currentPage === 'session_workbench';
  if (id === 'desktop') return currentPage === 'desktop';
  if (id === 'vibe_teaming') return currentPage === 'vibe_teaming';
  if (id === 'whisper') return currentPage === 'whisper';
  if (id === 'employees') return currentPage === 'employees';
  if (id === 'recipes') return currentPage === 'recipes' || currentPage === 'recipe_detail';
  if (id === 'todos') return currentPage === 'todos' || currentPage === 'todo_detail';
  if (id === 'schedules') return currentPage === 'schedules' || currentPage === 'schedule_detail';
  if (id === 'data_repo') return currentPage === 'data_repo';
  if (id === 'files') return currentPage === 'files';
  if (id === 'settings') return currentPage === 'settings';
  return false;
}

/**
 * recipes 下面 pin 着的配方页面，一个一行。
 *
 * 配方页面开在右侧之后，菜单里得有一条回到它的路——否则人切去 sessions 看一眼，
 * 页面就只能靠地址栏找回来。所以打开过的页面都在这里留一行，点一下回去，× 摘掉。
 *
 * 收起时只剩图标，名字交给 tooltip，跟上面几项同一个办法；× 也跟着收掉，40px 宽里
 * 两颗按钮挤在一起只会误点。摘掉正开着的那一页时退回配方清单，不留一张没有入口的页。
 */
function RecipeAppPinItems({ expanded }: { expanded: boolean }) {
  const { t } = useTranslation();
  const pins = useRecipeAppPins((s) => s.pins);
  const unpin = useRecipeAppPins((s) => s.unpin);
  const currentPage = usePageStore((s) => s.currentPage);
  const currentId = usePageStore((s) => s.currentRecipeAppId);
  const switchPage = usePageStore((s) => s.switchPage);

  if (pins.length === 0) return null;

  return (
    <div className="rail-subnav" role="group" aria-label={t('recipes.app.pinned')}>
      {pins.map((id) => {
        const { name, slot } = splitRecipeAppId(id);
        const label = `${name.replace(/_/g, ' ')}${slot ? ` · ${slot}` : ''}`;
        const active = currentPage === 'recipe_app' && currentId === id;
        return (
          <div key={id} className={`rail-subitem ${active ? 'rail-subitem--active' : ''}`}>
            <button
              type="button"
              className="rail-subitem-open"
              onClick={() => switchPage('recipe_app', id)}
              title={label}
              aria-current={active ? 'page' : undefined}
            >
              <span className="rail-item-icon">
                <AppWindow {...ICON} />
              </span>
              {expanded ? <span className="rail-item-label">{label}</span> : null}
            </button>
            {expanded ? (
              <button
                type="button"
                className="rail-subitem-unpin"
                onClick={() => {
                  unpin(id);
                  if (active) switchPage('recipes');
                }}
                title={t('recipes.app.unpin')}
                aria-label={`${t('recipes.app.unpin')} ${label}`}
              >
                <X size={12} strokeWidth={1.5} />
              </button>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

/**
 * files 下面 pin 着的目录或文件，一个一行。
 *
 * 与 `RecipeAppPinItems` 同一个排法：展开时显示文件夹或文件图标加短名，悬停出 × 摘掉；
 * 收起时只留图标，完整路径放在 tooltip 里。点一下切到文件页并直接跳进那个目录或打开那份文件。
 */
function FilePinItems({ expanded }: { expanded: boolean }) {
  const { t } = useTranslation();
  const pins = useFilePins((s) => s.pins);
  const unpin = useFilePins((s) => s.unpin);
  const openPin = useFilePins((s) => s.openPin);
  const activePath = useFilePins((s) => s.activePath);
  const currentPage = usePageStore((s) => s.currentPage);
  const switchPage = usePageStore((s) => s.switchPage);

  if (pins.length === 0) return null;

  return (
    <div className="rail-subnav" role="group" aria-label={t('files.pinned')}>
      {pins.map((item) => {
        const label = filePinLabel(item.path);
        const active = currentPage === 'files' && activePath === item.path;
        return (
          <div key={item.path} className={`rail-subitem ${active ? 'rail-subitem--active' : ''}`}>
            <button
              type="button"
              className="rail-subitem-open"
              onClick={() => {
                openPin(item);
                switchPage('files');
              }}
              title={item.path}
              aria-current={active ? 'page' : undefined}
            >
              <span className="rail-item-icon">
                {item.is_dir ? <Folder {...ICON} /> : <FileIcon {...ICON} />}
              </span>
              {expanded ? <span className="rail-item-label">{label}</span> : null}
            </button>
            {expanded ? (
              <button
                type="button"
                className="rail-subitem-unpin"
                onClick={() => unpin(item.path)}
                title={t('files.unpin')}
                aria-label={`${t('files.unpin')} ${label}`}
              >
                <X size={12} strokeWidth={1.5} />
              </button>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

const EXPANDED_KEY = 'sidebar-expanded';

/** 展开与否是人的选择，跨会话记住。读不到就按收起算——窄的那一档不会挡住任何东西。 */
function readExpanded(): boolean {
  try {
    return localStorage.getItem(EXPANDED_KEY) === '1';
  } catch {
    return false;
  }
}

/**
 * 三档额度，三行：名称 · 细条 · 百分比。
 *
 * 三档说的是三件事，谁也替代不了谁：本周某个型号（额度最紧的那一档）、本周全模型、当前
 * 五小时窗口。从前是三圈同心圆环加一列图例，环与图例要来回对，读不出哪圈是哪档；现在
 * 一行一档，名字、条子、数字排在同一行上。
 *
 * **条子是中性灰，达到 80% 才转告警橙。** 它常驻在栏底，说的是「还剩多少」，既不是动作
 * 也不是在跑，不该占一块绿；快用完时才需要人注意。
 *
 * 收起时栏里只有 40px 宽，只留三根细条，不写名称与百分比；细账（含重置时间）在悬停
 * 说明里，人要看更细的，旁边就是用量月历。
 */
function UsageBars({ expanded }: { expanded: boolean }) {
  const { t } = useTranslation();
  const disabledHarnesses = useDisabledHarnesses();
  const claudeDisabled = isHarnessDisabled('claude', disabledHarnesses);
  const usage = useClaudeUsage({ disabled: claudeDisabled });

  if (claudeDisabled || !usage?.available || usage.disabled) return null;

  /* 每一档有两个名字。行里的名字只有 62px 宽，长名一定被切掉，所以行里用短名；
     鼠标停下来时空间不要钱，tooltip 用把话说全的那个。 */
  const rows: Array<{ key: string; name: string; longName: string; bucket: ClaudeUsageBucket }> =
    [];
  if (usage.week_model) {
    // 型号的名字跟着账号走（Fable / Opus / …），照 Claude Code 报的原话显示。
    const model = usage.week_model.label ?? t('sidebar.usage.weekModel');
    rows.push({ key: 'model', name: model, longName: model, bucket: usage.week_model });
  }
  if (usage.week_all) {
    rows.push({
      key: 'all',
      name: t('sidebar.usage.weekAll'),
      longName: t('sidebar.usage.weekAllLong'),
      bucket: usage.week_all,
    });
  }
  if (usage.session) {
    rows.push({
      key: 'session',
      name: t('sidebar.usage.session'),
      longName: t('sidebar.usage.sessionLong'),
      bucket: usage.session,
    });
  }
  if (rows.length === 0) return null;

  const describe = ({ longName, bucket }: (typeof rows)[number]) =>
    bucket.resets_at
      ? t('sidebar.usage.tooltipReset', {
          name: longName,
          percent: bucket.percent,
          reset: bucket.resets_at,
        })
      : t('sidebar.usage.tooltip', { name: longName, percent: bucket.percent });

  return (
    <div
      className="rail-usage"
      role="group"
      aria-label={t('sidebar.usage.label')}
      title={expanded ? undefined : rows.map(describe).join('\n')}
    >
      {expanded ? <div className="rail-usage-head">{t('sidebar.usage.heading')}</div> : null}
      {rows.map((row) => {
        const p = Math.min(100, Math.max(0, row.bucket.percent));
        return (
          <div
            key={row.key}
            className="rail-usage-row"
            data-usage={row.key}
            title={expanded ? describe(row) : undefined}
          >
            {expanded ? <span className="rail-usage-name">{row.name}</span> : null}
            <span className="rail-usage-bar" aria-hidden="true">
              {/* 0% 也留 1% 的一丝，让人看得出这里是一根条子而不是一块空。 */}
              <i
                className={`rail-usage-fill ${row.bucket.percent >= 80 ? 'rail-usage-fill--hot' : ''}`}
                style={{ width: `${Math.max(p, 1)}%` }}
              />
            </span>
            {expanded ? <span className="rail-usage-pct">{row.bucket.percent}%</span> : null}
            <span className="sr-only">{describe(row)}</span>
          </div>
        );
      })}
    </div>
  );
}

/**
 * 环境检查的入口，栏底图标行的第一颗。
 *
 * 从前它单占一行、旁边写着「Environment」，现在跟 tmux、月历排进同一行，只留图标与
 * 角标，名字交给 title。
 *
 * 角标那个数字是「缺了的必装项 + 能升的那些」加起来的个数，没有就不显示——常年挂着
 * 一个 0 等于常年占着一块地方说「没事」。
 *
 * **升级的状态住在这里，不住在浮窗里。** 升级是关了窗还在继续的事——它跑在服务端，
 * 界面开着没开着都不影响。状态如果跟着浮窗一起销毁，人关掉窗再打开看到的是一张干净
 * 的表，只能猜刚才那下是不是断了。这根栏从进页面到离开一直在，把状态放在它手上，
 * 浮窗随时关、随时开，接回来的都是同一轮升级。
 *
 * 正在升级时图标上转起来，人不用打开浮窗也知道机器上还在装东西。
 */
function RailEnvironment() {
  const { t } = useTranslation();
  const environment = useEnvironment();
  const [open, setOpen] = useState(false);

  // 升完立刻重新问一次版本号：表上那个数字变掉，才算这次升级交付了。
  const refreshAfterUpgrade = useCallback(() => {
    void environment.reload(false);
  }, [environment]);
  const upgrade = useEnvironmentUpgrade(refreshAfterUpgrade);

  const attention = countAttention(environment.data);
  const tooltip = upgrade.busy
    ? t('envCheck.railUpgrading')
    : t('envCheck.railTooltip', { n: attention });

  return (
    <>
      <button
        type="button"
        className="rail-tool"
        onClick={() => setOpen(true)}
        title={tooltip}
        aria-label={tooltip}
      >
        {upgrade.busy ? <Loader2 {...ICON} className="cs-spin" /> : <Gauge {...ICON} />}
        {/* 角标用告警橙：这个数字说的是「有几样要你处理」。 */}
        {!upgrade.busy && attention > 0 ? (
          <span className="rail-tool-count rail-tool-count--warn">{attention}</span>
        ) : null}
      </button>

      {/* 挂到 body 上，理由和月历那一处相同：左栏自己是一层堆叠上下文。 */}
      {open
        ? createPortal(
            <EnvironmentModal
              environment={environment}
              upgrade={upgrade}
              onClose={() => setOpen(false)}
            />,
            document.body
          )
        : null}
    </>
  );
}

/**
 * 栏底那一行图标：环境检查、tmux、用量月历，最右是深浅切换。
 *
 * 深浅色是两颗并排的按钮而不是一颗会变形的按钮：变形按钮上写的是「点了会变成什么」，
 * 人得先想一步才知道现在是哪一档；两颗并排写的是「现在是哪一档」，一眼就够。
 */
function RailTools() {
  const { t } = useTranslation();
  const { config, setTheme } = useAppStore();
  const [tmuxOpen, setTmuxOpen] = useState(false);
  const { total: tmuxTotal, totalMemoryMb } = useTmuxSessionCount();
  const theme = config?.theme === 'light' ? 'light' : 'dark';

  return (
    <div className="rail-tools">
      <RailEnvironment />

      {/* 会话数就写在图标旁边，不做成小红点：这个数字本身要能读出来，人是照着它
          决定该不该去清理的，一个点只说「有」，说不出「几个」。 */}
      <button
        type="button"
        className="rail-tool"
        onClick={() => setTmuxOpen(true)}
        title={t('tmuxSessions.railTooltip', { n: tmuxTotal, memory: totalMemoryMb })}
        aria-label={t('tmuxSessions.railTooltip', { n: tmuxTotal, memory: totalMemoryMb })}
      >
        <Terminal {...ICON} />
        <span className="rail-tool-count">{tmuxTotal}</span>
      </button>

      <div className="rail-theme" role="group" aria-label={t('sidebar.appearance.label')}>
        <button
          type="button"
          className={`rail-theme-btn ${theme === 'light' ? 'rail-theme-btn--on' : ''}`}
          onClick={() => setTheme('light')}
          title={t('sidebar.appearance.light')}
          aria-label={t('sidebar.appearance.light')}
          aria-pressed={theme === 'light'}
        >
          <Sun size={14} strokeWidth={1.5} />
        </button>
        <button
          type="button"
          className={`rail-theme-btn ${theme === 'dark' ? 'rail-theme-btn--on' : ''}`}
          onClick={() => setTheme('dark')}
          title={t('sidebar.appearance.dark')}
          aria-label={t('sidebar.appearance.dark')}
          aria-pressed={theme === 'dark'}
        >
          <Moon size={14} strokeWidth={1.5} />
        </button>
      </div>

      {tmuxOpen
        ? createPortal(<TmuxSessionsModal onClose={() => setTmuxOpen(false)} />, document.body)
        : null}
    </div>
  );
}

export default function Sidebar() {
  const { t } = useTranslation();
  const { currentPage, switchPage } = useAppStore();
  const setUiVersion = useUiVersionStore((s) => s.setUiVersion);
  const [expanded, setExpanded] = useState(readExpanded);

  const toggle = () => {
    setExpanded((v) => {
      const next = !v;
      try {
        localStorage.setItem(EXPANDED_KEY, next ? '1' : '0');
      } catch {
        // 存不下就只影响下次打开时的初始宽度，本次仍然照常展开
      }
      return next;
    });
  };

  const isActive = (id: PageType) => isNavItemActive(id, currentPage);

  const renderItem = (item: RailItem) => (
    <button
      key={item.id}
      type="button"
      className={`rail-item ${isActive(item.id) ? 'rail-item--active' : ''}`}
      onClick={() => switchPage(item.id)}
      title={t(item.labelKey)}
      aria-current={isActive(item.id) ? 'page' : undefined}
    >
      <span className="rail-item-icon">{item.icon}</span>
      {expanded ? <span className="rail-item-label">{t(item.labelKey)}</span> : null}
    </button>
  );

  return (
    <nav className={`rail ${expanded ? 'rail--expanded' : ''}`} aria-label="Primary">
      <div className="rail-head">
        <img src="/icons/logo-64.png" alt="" className="rail-logo" />
        {expanded ? <span className="rail-wordmark">frago</span> : null}
        <button
          type="button"
          className="rail-toggle"
          onClick={toggle}
          title={expanded ? t('sidebar.collapse.collapse') : t('sidebar.collapse.expand')}
          aria-label={expanded ? t('sidebar.collapse.collapse') : t('sidebar.collapse.expand')}
          aria-pressed={expanded}
        >
          <PanelLeft {...ICON} />
        </button>
      </div>

      <div className="rail-nav">
        {NAV_ITEMS.map((item) =>
          item.id === 'recipes' ? (
            <div key={item.id} className="rail-group">
              {renderItem(item)}
              <RecipeAppPinItems expanded={expanded} />
            </div>
          ) : item.id === 'files' ? (
            <div key={item.id} className="rail-group">
              {renderItem(item)}
              <FilePinItems expanded={expanded} />
            </div>
          ) : (
            renderItem(item)
          )
        )}
      </div>

      <div className="rail-spacer" />

      <div className="rail-foot">
        <button
          type="button"
          className="rail-v2-switch"
          data-testid="switch-to-v2-btn"
          onClick={() => setUiVersion('v2')}
          title={t('osV2.switchToV2Tooltip')}
          aria-label={t('osV2.switchToV2Tooltip')}
        >
          <Sparkles size={14} strokeWidth={1.7} />
          {expanded ? (
            <>
              <span className="rail-v2-switch-label">{t('osV2.switchToV2')}</span>
              <span className="rail-v2-switch-pill">{t('osV2.switchToV2Pill')}</span>
            </>
          ) : (
            <span className="rail-v2-switch-badge">{t('osV2.switchToV2Badge')}</span>
          )}
        </button>
        <UsageBars expanded={expanded} />
        <AutoUpdateRailCard expanded={expanded} />
        <RailTools />
      </div>
    </nav>
  );
}
