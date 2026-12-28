/**
 * 地址与页面的对应关系。
 *
 * 在这之前界面没有地址一说：点进配方详情，地址栏还停在首页，刷一下就被弹回会话
 * 工作台；想把某一页发给别人，只能发一句"你自己点进去"。这份表把每一页配上一个
 * 地址，刷新、前进后退、收藏、分享才成立。
 *
 * 走的是 `#` 后面那一截，不是真实路径。原因是这套界面同时要在浏览器里（http://）
 * 和桌面壳里（file://）跑，打包时资源路径是相对的（vite `base: './'`）——真实路径
 * 一深，`./assets/x.js` 就会去 `/todos/assets/x.js` 找，两边一起白屏。`#` 后面的
 * 内容不参与资源寻址，两种壳里表现一致。
 */

import type { PageType } from '@/stores/pageStore';

/** 地址栏里没有内容时落在哪一页。 */
export const HOME_PAGE: PageType = 'session_workbench';

/**
 * 每一页占地址的哪一段。
 *
 * 详情页与它的清单页共用同一段（`/recipes` 与 `/recipes/<名字>`），因为它们本来
 * 就是同一件东西的两个深浅——分成两段会让地址读起来像两个不相干的地方。
 */
const PAGE_SEGMENT: Record<PageType, string> = {
  live: 'live',
  session_workbench: 'sessions',
  desktop: 'desktop',
  // 远程协助：手把手帮对方操作 Frago（主路由 /assist，兼容旧地址 /pairs、/teams、/teaming）。
  vibe_teaming: 'assist',
  // 好友：无服务器私密加密直连，交流请教与代理指导（主路由 /friends，兼容旧地址 /whisper）。
  whisper: 'friends',
  // 员工页自成一段，与远程协助（`/assist`）分开：员工是这台机器上的岗位编制与领地。
  employees: 'employees',
  dashboard: 'dashboard',
  tasks: 'tasks',
  task_detail: 'tasks',
  recipes: 'recipes',
  recipe_detail: 'recipes',
  // 配方页面开在界面右侧：`/app/<配方名>`，非默认槽位是 `/app/<配方名>/<槽位>`。
  // 段名跟服务端发页面的 `/app/<配方名>/` 同一个词，人从一个地址认得出另一个。
  recipe_app: 'app',
  data_repo: 'data',
  todos: 'todos',
  todo_detail: 'todos',
  schedules: 'schedules',
  schedule_detail: 'schedules',
  skills: 'skills',
  guide: 'guide',
  files: 'files',
  settings: 'settings',
  newTask: 'new',
  workspace: 'workspace',
  project_detail: 'workspace',
};

/** 某一段后面再跟一个编号时，落到哪一页。 */
const DETAIL_PAGE: Record<string, PageType> = {
  sessions: 'session_workbench',
  employees: 'employees',
  friends: 'whisper',
  whisper: 'whisper',
  assist: 'vibe_teaming',
  tasks: 'task_detail',
  recipes: 'recipe_detail',
  app: 'recipe_app',
  todos: 'todo_detail',
  schedules: 'schedule_detail',
  workspace: 'project_detail',
};

/** 设置页支持深链透传的一级 Tab 与常规页子 Tab 白名单（非法子段仍归流到 /settings）。 */
export const SETTINGS_VALID_TABS = new Set<string>([
  'capability',
  'general',
  'models',
  'desktop',
  'channels',
  'appearance',
  'about',
]);

export const SETTINGS_VALID_GENERAL_SUBS = new Set<string>([
  'harnesses',
  'sidecar',
  'profiles',
]);

/** 校验并规范化 `/settings/<tab>[/<sub>]` 的合法子段；不合法时返回 null。 */
export function normalizeSettingsSubpath(rawSubpath: string): string | null {
  const parts = rawSubpath.split('/').filter(Boolean);
  if (parts.length === 0) return null;
  const [tab, sub] = parts;
  if (!SETTINGS_VALID_TABS.has(tab)) return null;
  if (tab === 'general' && sub && SETTINGS_VALID_GENERAL_SUBS.has(sub)) {
    return `general/${sub}`;
  }
  return tab;
}

/** 某一段单独出现时（后面没有编号），落到哪一页。 */
const LIST_PAGE: Record<string, PageType> = (() => {
  const table: Record<string, PageType> = {};
  // 反向查表时详情页会与清单页争同一段。清单页赢：`/recipes` 该是清单，不是一个
  // 缺了编号的详情。`sessions` 清单与单场会话详情共用 `session_workbench`，两头都认。
  for (const [page, segment] of Object.entries(PAGE_SEGMENT) as [PageType, string][]) {
    if (
      DETAIL_PAGE[segment] === page &&
      segment !== 'sessions' &&
      segment !== 'employees' &&
      segment !== 'friends' &&
      segment !== 'assist'
    ) {
      continue;
    }
    table[segment] = page;
  }
  // 改过名的旧段全量无损兼容：由 `useHashRoute` 自动规范化写回新地址 `/friends` 与 `/assist`。
  table.whisper = 'whisper';
  table.pairs = 'vibe_teaming';
  table.teams = 'vibe_teaming';
  table.teaming = 'vibe_teaming';
  return table;
})();

export interface Route {
  page: PageType;
  /** 详情页的编号；清单页为 null。 */
  id: string | null;
}

/** 这一页的地址是什么，形如 `/recipes/my-recipe` 或 `/settings/models`。 */
export function pathForPage(page: PageType, id?: string | null): string {
  const segment = PAGE_SEGMENT[page] ?? PAGE_SEGMENT[HOME_PAGE];
  if (!id) return `/${segment}`;
  if (page === 'settings') {
    const validSub = normalizeSettingsSubpath(id);
    return validSub ? `/${segment}/${validSub}` : `/${segment}`;
  }
  return `/${segment}/${encodeURIComponent(id)}`;
}

/**
 * 把一截地址读成页面。
 *
 * 认不出来的一律回首页，NEVER 渲染一张空白页：地址是人手敲的、是从聊天记录里粘
 * 来的，敲错一个字母就白屏，比回到首页糟得多。
 */
export function parsePath(raw: string): Route {
  const cleaned = raw.replace(/^#/, '').split('?')[0];
  const parts = cleaned.split('/').filter(Boolean).map((part) => {
    try {
      return decodeURIComponent(part);
    } catch {
      // 地址里有半截百分号编码。原样留着，让它去认段名，认不出就回首页。
      return part;
    }
  });

  if (parts.length === 0) return { page: HOME_PAGE, id: null };

  const [segment, ...rest] = parts;
  const id = rest.join('/');

  if (id) {
    // 虚拟桌面常驻在左侧菜单 desktop 项下，不作为 recipes 下面的临时子项。
    if (segment === 'app' && (id === 'agent_os' || id.startsWith('agent_os/'))) {
      return { page: 'desktop', id: null };
    }
    // 设置页合法二级 Tab 深链（如 `/settings/models`、`/settings/general/sidecar`）原样透传；
    // 非法子段（如 `/settings/oauth`）仍归流到 `/settings`。
    if (segment === 'settings') {
      const validSettingsSub = normalizeSettingsSubpath(id);
      if (validSettingsSub) return { page: 'settings', id: validSettingsSub };
    }
    const detail = DETAIL_PAGE[segment];
    if (detail) return { page: detail, id };
    // 这一段本来就没有详情页（`/settings/什么什么`）。当清单页处理，别把多出来的
    // 那截当编号塞进去。
  }

  const list = LIST_PAGE[segment];
  if (list) return { page: list, id: null };

  return { page: HOME_PAGE, id: null };
}

/**
 * 地址栏现在指着哪一页。
 *
 * 优先读 `#` 后面的路由；若没有 `#` 路由且当前在 `http(s)` 下直接访问了真实路径
 * （如 `/sessions/<session_id>`），回退解析 `pathname`，随后由 `writeLocationRoute`
 * 统一归一到 `/#/<路径>`。
 */
export function readLocationRoute(): Route {
  if (typeof window === 'undefined') return { page: HOME_PAGE, id: null };
  const hash = window.location.hash;
  if (hash && hash !== '#' && hash !== '#/') {
    return parsePath(hash);
  }
  if (
    (window.location.protocol === 'http:' || window.location.protocol === 'https:') &&
    window.location.pathname &&
    window.location.pathname !== '/' &&
    window.location.pathname !== '/index.html'
  ) {
    return parsePath(window.location.pathname);
  }
  return parsePath(hash);
}

/**
 * 把地址栏改成这一页。
 *
 * 已经指着同一页时什么都不做——重复的记录会让后退键退不动，人会以为界面卡了。
 * 若最初是从 `/sessions/<id>` 这类真实路径进来的，写回时一并把 `pathname` 收回 `/`，
 * 避免地址栏变成 `/sessions/<id>#/sessions/<id>`。
 */
export function writeLocationRoute(path: string, replace = false): void {
  if (typeof window === 'undefined') return;
  const target = `#${path}`;
  const isHttp =
    window.location.protocol === 'http:' || window.location.protocol === 'https:';
  const basePath =
    isHttp && window.location.pathname !== '/' && window.location.pathname !== '/index.html'
      ? '/'
      : window.location.pathname;
  if (window.location.hash === target && window.location.pathname === basePath) return;
  const url = `${basePath}${window.location.search}${target}`;
  if (replace) {
    window.history.replaceState(null, '', url);
  } else {
    window.history.pushState(null, '', url);
  }
}
