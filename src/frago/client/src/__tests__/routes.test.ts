/**
 * 地址与页面的对应关系。
 *
 * 这份用例守的是"刷新之后还停在原处"这件事本身：每一页要能写出一个地址，那个地址
 * 要能读回同一页。任何一头断掉，人在子页面按一下刷新就会被弹回首页——这正是这套
 * 表要终结的那个毛病。
 */

import { describe, expect, it } from 'vitest';
import {
  HOME_PAGE,
  parsePath,
  pathForPage,
  readLocationRoute,
  writeLocationRoute,
} from '@/routes';
import type { PageType } from '@/stores/pageStore';

describe('pathForPage', () => {
  it('清单页写成一段', () => {
    expect(pathForPage('recipes')).toBe('/recipes');
    expect(pathForPage('todos')).toBe('/todos');
    expect(pathForPage('session_workbench')).toBe('/sessions');
  });

  it('详情页把编号缀在同一段后面', () => {
    expect(pathForPage('session_workbench', 'ac80fa5f-03dc-407a-b464-7c29ef5f456e')).toBe(
      '/sessions/ac80fa5f-03dc-407a-b464-7c29ef5f456e'
    );
    expect(pathForPage('recipe_detail', 'my-recipe')).toBe('/recipes/my-recipe');
    expect(pathForPage('todo_detail', '20260627-fix-todo-id')).toBe('/todos/20260627-fix-todo-id');
  });

  it('编号里的特殊字符要转义，否则地址会被读成多一层', () => {
    expect(pathForPage('todo_detail', 'a/b')).toBe('/todos/a%2Fb');
  });
});

describe('parsePath', () => {
  it('地址栏是空的就落在首页', () => {
    expect(parsePath('')).toEqual({ page: HOME_PAGE, id: null });
    expect(parsePath('#')).toEqual({ page: HOME_PAGE, id: null });
    expect(parsePath('#/')).toEqual({ page: HOME_PAGE, id: null });
  });

  it('一段读成清单页，不是缺了编号的详情页', () => {
    expect(parsePath('#/recipes')).toEqual({ page: 'recipes', id: null });
    expect(parsePath('#/todos')).toEqual({ page: 'todos', id: null });
  });

  it('两段读成详情页', () => {
    expect(parsePath('#/sessions/ac80fa5f-03dc-407a-b464-7c29ef5f456e')).toEqual({
      page: 'session_workbench',
      id: 'ac80fa5f-03dc-407a-b464-7c29ef5f456e',
    });
    expect(parsePath('/sessions/ac80fa5f-03dc-407a-b464-7c29ef5f456e')).toEqual({
      page: 'session_workbench',
      id: 'ac80fa5f-03dc-407a-b464-7c29ef5f456e',
    });
    expect(parsePath('#/recipes/my-recipe')).toEqual({ page: 'recipe_detail', id: 'my-recipe' });
    expect(parsePath('#/todos/20260627-x')).toEqual({ page: 'todo_detail', id: '20260627-x' });
    expect(parsePath('#/workspace/run-9')).toEqual({ page: 'project_detail', id: 'run-9' });
    expect(parsePath('#/schedules/sch_1a2b3c4d')).toEqual({
      page: 'schedule_detail',
      id: 'sch_1a2b3c4d',
    });
  });

  it('认不出来的地址回首页，NEVER 留一张白页', () => {
    // 从聊天记录里粘来的地址、手敲错一个字母都会走到这里。白屏比回首页糟得多。
    expect(parsePath('#/根本没有这一页')).toEqual({ page: HOME_PAGE, id: null });
  });

  it('远程协助页主路由为 /assist 与 /assist/<code>；旧地址 /pairs、/teams、/teaming 全部无损兼容', () => {
    expect(pathForPage('vibe_teaming')).toBe('/assist');
    expect(pathForPage('vibe_teaming', 'W4K9R7T2P8')).toBe('/assist/W4K9R7T2P8');
    expect(parsePath('#/assist')).toEqual({ page: 'vibe_teaming', id: null });
    expect(parsePath('#/assist/W4K9R7T2P8')).toEqual({
      page: 'vibe_teaming',
      id: 'W4K9R7T2P8',
    });
    expect(parsePath('/assist/W4K9R7T2P8')).toEqual({
      page: 'vibe_teaming',
      id: 'W4K9R7T2P8',
    });
    expect(parsePath('#/pairs')).toEqual({ page: 'vibe_teaming', id: null });
    expect(parsePath('#/teams')).toEqual({ page: 'vibe_teaming', id: null });
    expect(parsePath('#/teaming')).toEqual({ page: 'vibe_teaming', id: null });
  });

  it('员工页有自己的 /employees 与单员工 L2 深链 /employees/<id>；远程协助的旧别名仍然只落远程协助页', () => {
    expect(pathForPage('employees')).toBe('/employees');
    expect(pathForPage('employees', 'frago-developer')).toBe('/employees/frago-developer');
    expect(pathForPage('employees', '__independent__')).toBe('/employees/__independent__');
    expect(parsePath('#/employees')).toEqual({ page: 'employees', id: null });
    expect(parsePath('#/employees/frago-developer')).toEqual({
      page: 'employees',
      id: 'frago-developer',
    });
    expect(parsePath('#/employees/__independent__')).toEqual({
      page: 'employees',
      id: '__independent__',
    });
    expect(parsePath('#/teams')).toEqual({ page: 'vibe_teaming', id: null });
  });

  it('好友主路由 /friends 与深链 /friends/<channel_id> 严格隔离于 /assist，且无损兼容旧 /whisper', () => {
    expect(pathForPage('whisper')).toBe('/friends');
    expect(pathForPage('whisper', 'ch_a1b2c3d4')).toBe('/friends/ch_a1b2c3d4');
    expect(parsePath('#/friends')).toEqual({ page: 'whisper', id: null });
    expect(parsePath('#/friends/ch_a1b2c3d4')).toEqual({
      page: 'whisper',
      id: 'ch_a1b2c3d4',
    });
    expect(parsePath('/friends/ch_a1b2c3d4')).toEqual({
      page: 'whisper',
      id: 'ch_a1b2c3d4',
    });
    expect(parsePath('#/whisper')).toEqual({ page: 'whisper', id: null });
    expect(parsePath('#/whisper/ch_a1b2c3d4')).toEqual({
      page: 'whisper',
      id: 'ch_a1b2c3d4',
    });
    expect(parsePath('/whisper/ch_a1b2c3d4')).toEqual({
      page: 'whisper',
      id: 'ch_a1b2c3d4',
    });
    expect(parsePath('#/assist')).toEqual({ page: 'vibe_teaming', id: null });
  });

  it('没有详情页的那一段，多出来的一截不当编号', () => {
    expect(parsePath('#/settings/oauth')).toEqual({ page: 'settings', id: null });
  });

  it('QA-P1-01：设置页合法二级 Tab（如 /settings/models 与 /settings/general/sidecar）透传子段不被剥离', () => {
    expect(parsePath('#/settings/models')).toEqual({ page: 'settings', id: 'models' });
    expect(parsePath('/settings/models')).toEqual({ page: 'settings', id: 'models' });
    expect(parsePath('#/settings/general/sidecar')).toEqual({
      page: 'settings',
      id: 'general/sidecar',
    });
    expect(pathForPage('settings', 'models')).toBe('/settings/models');
    expect(pathForPage('settings', 'general/sidecar')).toBe('/settings/general/sidecar');
    expect(pathForPage('settings', 'invalid-tab')).toBe('/settings');
  });

  it('前面的井号可有可无', () => {
    expect(parsePath('/todos/abc')).toEqual({ page: 'todo_detail', id: 'abc' });
  });

  it('查询串不参与判定', () => {
    expect(parsePath('#/todos?from=mail')).toEqual({ page: 'todos', id: null });
  });

  it('半截百分号编码不该把整页搞崩', () => {
    expect(() => parsePath('#/todos/%E4')).not.toThrow();
  });
});

describe('写出去再读回来', () => {
  const cases: [PageType, string | null][] = [
    ['session_workbench', null],
    ['session_workbench', 'ac80fa5f-03dc-407a-b464-7c29ef5f456e'],
    ['desktop', null],
    ['whisper', null],
    ['whisper', 'ch_a1b2c3d4'],
    ['vibe_teaming', null],
    ['vibe_teaming', 'W4K9R7T2P8'],
    ['employees', null],
    ['recipes', null],
    ['recipe_detail', 'my-recipe'],
    ['todos', null],
    ['todo_detail', '20260627-fix-todo-id-slug-pinyin-garbage'],
    ['schedules', null],
    ['schedule_detail', 'sch_1a2b3c4d'],
    ['data_repo', null],
    ['skills', null],
    ['settings', null],
    ['workspace', null],
    ['project_detail', 'run-9'],
    ['tasks', null],
    ['task_detail', 't-1'],
    ['guide', null],
    ['newTask', null],
  ];

  it.each(cases)('%s 写出去的地址读回来还是同一页', (page, id) => {
    expect(parsePath(pathForPage(page, id))).toEqual({ page, id });
  });

  it('配方页面：名字一段，非默认槽位再跟一段', () => {
    expect(parsePath('#/app/demo_recipe')).toEqual({ page: 'recipe_app', id: 'demo_recipe' });
    // 服务端没人接时交给浏览器的就是这个写法（viewer/browser.py webui_url_for）
    expect(parsePath('#/app/demo_recipe/2024-2025')).toEqual({
      page: 'recipe_app',
      id: 'demo_recipe/2024-2025',
    });
    expect(parsePath(pathForPage('recipe_app', 'demo_recipe/x'))).toEqual({
      page: 'recipe_app',
      id: 'demo_recipe/x',
    });
  });

  it('agent_os 常驻在左侧菜单 desktop 项下，#/app/agent_os 归流到 desktop 页', () => {
    expect(parsePath('#/desktop')).toEqual({ page: 'desktop', id: null });
    expect(parsePath('#/app/agent_os')).toEqual({ page: 'desktop', id: null });
    expect(parsePath('#/app/agent_os/default')).toEqual({ page: 'desktop', id: null });
  });

  it('只有 /app 一段不是一个页面，回首页', () => {
    expect(parsePath('#/app')).toEqual({ page: HOME_PAGE, id: null });
  });

  it('编号里带斜杠也转得回来', () => {
    expect(parsePath(pathForPage('todo_detail', 'a/b'))).toEqual({
      page: 'todo_detail',
      id: 'a/b',
    });
  });

  it('浏览器直接访问 /sessions/<id> 真实路径时，readLocationRoute 读出会话详情且 writeLocationRoute 归一到 /#/sessions/<id>', () => {
    const sid = 'ac80fa5f-03dc-407a-b464-7c29ef5f456e';
    window.history.replaceState(null, '', `/sessions/${sid}`);
    expect(window.location.pathname).toBe(`/sessions/${sid}`);
    expect(window.location.hash).toBe('');

    const route = readLocationRoute();
    expect(route).toEqual({ page: 'session_workbench', id: sid });

    writeLocationRoute(pathForPage(route.page, route.id), true);
    expect(window.location.pathname).toBe('/');
    expect(window.location.hash).toBe(`#/sessions/${sid}`);
  });

  it('QA-P1-01：浏览器直接访问 /settings/models 真实路径时，readLocationRoute 保留 models 子段并归一到 /#/settings/models', () => {
    window.history.replaceState(null, '', '/settings/models');
    const route = readLocationRoute();
    expect(route).toEqual({ page: 'settings', id: 'models' });

    writeLocationRoute(pathForPage(route.page, route.id), true);
    expect(window.location.pathname).toBe('/');
    expect(window.location.hash).toBe('#/settings/models');
  });
});
