import { beforeEach, describe, expect, it, vi } from 'vitest';

// Mock the API layer so no real network / pywebview call happens.
vi.mock('@/api', () => ({
  getConfig: vi.fn(),
  getRecipes: vi.fn(),
  getSkills: vi.fn(),
  getEmployees: vi.fn(),
  getSystemStatus: vi.fn(),
  getCommunityRecipes: vi.fn(),
  updateConfig: vi.fn(),
  checkGitHubStarred: vi.fn(),
  toggleGitHubStar: vi.fn(),
}));

// Mock i18n so setLanguage doesn't touch the real instance.
vi.mock('@/i18n', () => ({
  default: { changeLanguage: vi.fn(), language: 'en' },
}));

import * as api from '@/api';
import i18n from '@/i18n';
import { useDataStore } from '../dataStore';
import { useUIStore } from '../uiStore';

const initial = useDataStore.getState();

function reset() {
  localStorage.clear();
  vi.clearAllMocks();
  useDataStore.setState({
    config: null,
    recipes: [],
    communityRecipes: [],
    skills: [],
    employees: [],
    employeesLoaded: false,
    employeesVersion: 0,
    systemStatus: null,
    dataVersion: 0,
    dataInitialized: false,
    versionInfo: null,
    updateStatus: null,
    githubStarStatus: { isStarred: null, ghConfigured: false, isLoading: false },
  });
}

describe('dataStore — direct setters', () => {
  beforeEach(reset);

  it('setRecipes / setCommunityRecipes / setSkills replace the cached collection', () => {
    useDataStore.getState().setRecipes([{ name: 'r' } as never]);
    useDataStore.getState().setCommunityRecipes([{ name: 'c' } as never]);
    useDataStore.getState().setSkills([{ name: 's' } as never]);
    const s = useDataStore.getState();
    expect(s.recipes).toEqual([{ name: 'r' }]);
    expect(s.communityRecipes).toEqual([{ name: 'c' }]);
    expect(s.skills).toEqual([{ name: 's' }]);
  });

  it('setSkills / loadSkills / setDataFromPush preserve array reference when skill contents are unchanged', async () => {
    const first = [
      { name: 'git-push', description: 'push', icon: null, file_path: '/a/SKILL.md' },
    ];
    useDataStore.getState().setSkills(first);
    const ref1 = useDataStore.getState().skills;

    // 传入结构完全一致的新数组引用 → 复用原引用
    useDataStore.getState().setSkills([
      { name: 'git-push', description: 'push', icon: null, file_path: '/a/SKILL.md' },
    ]);
    expect(useDataStore.getState().skills).toBe(ref1);

    // loadSkills 返回结构一致的数据 → 复用原引用
    vi.mocked(api.getSkills).mockResolvedValue([
      { name: 'git-push', description: 'push', icon: null, file_path: '/a/SKILL.md' },
    ]);
    await useDataStore.getState().loadSkills();
    expect(useDataStore.getState().skills).toBe(ref1);

    // setDataFromPush 推送结构一致的 skills → 复用原引用
    useDataStore.getState().setDataFromPush({
      version: 2,
      skills: [{ name: 'git-push', description: 'push', icon: null, file_path: '/a/SKILL.md' }],
    });
    expect(useDataStore.getState().skills).toBe(ref1);

    // 内容实际变更时正常替换新数组引用
    useDataStore.getState().setSkills([
      { name: 'git-push', description: 'updated', icon: null, file_path: '/a/SKILL.md' },
    ]);
    expect(useDataStore.getState().skills).not.toBe(ref1);
    expect(useDataStore.getState().skills[0].description).toBe('updated');
  });

  it('setVersionInfo / setUpdateStatus store the value', () => {
    useDataStore.getState().setVersionInfo({ tag: '1' } as never);
    useDataStore.getState().setUpdateStatus({ status: 'idle' } as never);
    expect(useDataStore.getState().versionInfo).toEqual({ tag: '1' });
    expect(useDataStore.getState().updateStatus).toEqual({ status: 'idle' });
  });

  it('upsertEmployee / removeEmployee / invalidateEmployees maintain C2 write-through consistency', () => {
    useDataStore.getState().setEmployees([
      { member_post_id: 'stock', title: 'Stock' },
      { member_post_id: 'dev', title: 'Dev' },
    ]);
    const v1 = useDataStore.getState().employeesVersion;
    expect(useDataStore.getState().employeesLoaded).toBe(true);

    // Update existing employee in place
    useDataStore.getState().upsertEmployee({ member_post_id: 'dev', title: 'Dev v2' });
    expect(useDataStore.getState().employees.find((e) => e.member_post_id === 'dev')?.title).toBe(
      'Dev v2'
    );
    expect(useDataStore.getState().employeesVersion).toBe(v1 + 1);

    // Insert new employee at head
    useDataStore.getState().upsertEmployee({ member_post_id: 'pm', title: 'PM' });
    expect(useDataStore.getState().employees[0].member_post_id).toBe('pm');

    // Remove employee
    useDataStore.getState().removeEmployee('dev');
    expect(useDataStore.getState().employees.map((e) => e.member_post_id)).toEqual(['pm', 'stock']);

    // Invalidate marks cache stale without throwing
    useDataStore.getState().invalidateEmployees();
    expect(useDataStore.getState().employeesLoaded).toBe(false);
  });
});

describe('dataStore — load actions', () => {
  beforeEach(reset);

  it('loadRecipes stores the fetched list', async () => {
    vi.mocked(api.getRecipes).mockResolvedValue([{ name: 'a' } as never]);
    await useDataStore.getState().loadRecipes();
    expect(useDataStore.getState().recipes).toEqual([{ name: 'a' }]);
  });

  it('loadRecipes swallows errors and leaves state unchanged', async () => {
    vi.mocked(api.getRecipes).mockRejectedValue(new Error('boom'));
    await useDataStore.getState().loadRecipes();
    expect(useDataStore.getState().recipes).toEqual([]);
  });

  it('loadSkills / loadEmployees / loadSystemStatus / loadCommunityRecipes store their fetched data', async () => {
    vi.mocked(api.getSkills).mockResolvedValue([{ name: 'sk' } as never]);
    vi.mocked(api.getEmployees).mockResolvedValue([
      { member_post_id: 'frago-developer', title: 'frago Developer' } as never,
    ]);
    vi.mocked(api.getSystemStatus).mockResolvedValue({ cpu_percent: 1 } as never);
    vi.mocked(api.getCommunityRecipes).mockResolvedValue([{ name: 'cr' } as never]);
    await useDataStore.getState().loadSkills();
    await useDataStore.getState().loadEmployees();
    await useDataStore.getState().loadSystemStatus();
    await useDataStore.getState().loadCommunityRecipes();
    const s = useDataStore.getState();
    expect(s.skills).toEqual([{ name: 'sk' }]);
    expect(s.employees).toEqual([{ member_post_id: 'frago-developer', title: 'frago Developer' }]);
    expect(s.employeesLoaded).toBe(true);
    expect(s.systemStatus).toEqual({ cpu_percent: 1 });
    expect(s.communityRecipes).toEqual([{ name: 'cr' }]);
  });

  it('loadConfig preserves browser-detected zh on fresh machine when language_configured is false', async () => {
    (i18n as { language: string }).language = 'zh';
    vi.mocked(api.getConfig).mockResolvedValue({
      theme: 'dark',
      language: 'en',
      language_configured: false,
      agent_language: '',
      max_history_items: 100,
      shortcuts: {},
    });

    await useDataStore.getState().loadConfig();

    expect(useDataStore.getState().config?.language).toBe('zh');
    expect(i18n.changeLanguage).not.toHaveBeenCalled();
    expect(api.updateConfig).not.toHaveBeenCalled();
    expect(localStorage.getItem('language')).toBeNull();
    (i18n as { language: string }).language = 'en';
  });

  it('loadConfig adopts backend language when language_configured is true and localStorage is empty', async () => {
    (i18n as { language: string }).language = 'zh';
    vi.mocked(api.getConfig).mockResolvedValue({
      theme: 'dark',
      language: 'en',
      language_configured: true,
      agent_language: '',
      max_history_items: 100,
      shortcuts: {},
    });

    await useDataStore.getState().loadConfig();

    expect(i18n.changeLanguage).toHaveBeenCalledWith('en');
    expect(localStorage.getItem('language')).toBe('en');
    (i18n as { language: string }).language = 'en';
  });
});

describe('dataStore — setDataFromPush version gating', () => {
  beforeEach(reset);

  it('applies a newer version and marks initialized', () => {
    useDataStore.getState().setDataFromPush({ version: 5, recipes: [{ name: 'x' } as never] });
    const s = useDataStore.getState();
    expect(s.dataVersion).toBe(5);
    expect(s.dataInitialized).toBe(true);
    expect(s.recipes).toEqual([{ name: 'x' }]);
  });

  it('ignores an older version', () => {
    useDataStore.setState({ dataVersion: 10 });
    useDataStore.getState().setDataFromPush({ version: 3, recipes: [{ name: 'y' } as never] });
    const s = useDataStore.getState();
    expect(s.dataVersion).toBe(10);
    expect(s.recipes).toEqual([]);
  });

  it('auto-increments the version when none is supplied', () => {
    useDataStore.setState({ dataVersion: 7 });
    useDataStore.getState().setDataFromPush({ skills: [{ name: 'z' } as never] });
    expect(useDataStore.getState().dataVersion).toBe(8);
  });
});

describe('dataStore — updateConfig', () => {
  beforeEach(reset);

  it('optimistically merges then keeps the change on success', async () => {
    useDataStore.setState({ config: { theme: 'dark', language: 'en' } as never });
    vi.mocked(api.updateConfig).mockResolvedValue({ status: 'ok' } as never);
    await useDataStore.getState().updateConfig({ language: 'zh' } as never);
    expect(useDataStore.getState().config).toMatchObject({ theme: 'dark', language: 'zh' });
  });

  it('rolls back and shows an error toast on failure', async () => {
    const original = { theme: 'dark', language: 'en' };
    useDataStore.setState({ config: original as never });
    useUIStore.setState({ toasts: [] });
    vi.mocked(api.updateConfig).mockRejectedValue(new Error('nope'));
    await useDataStore.getState().updateConfig({ language: 'zh' } as never);
    expect(useDataStore.getState().config).toEqual(original);
    expect(useUIStore.getState().toasts.some((t) => t.type === 'error')).toBe(true);
  });

  it('is a no-op when there is no config loaded', async () => {
    await useDataStore.getState().updateConfig({ language: 'zh' } as never);
    expect(api.updateConfig).not.toHaveBeenCalled();
    expect(useDataStore.getState().config).toBeNull();
  });
});

describe('dataStore — GitHub star', () => {
  beforeEach(reset);

  it('checkGitHubStar populates status from the API', async () => {
    vi.mocked(api.checkGitHubStarred).mockResolvedValue({
      is_starred: true,
      gh_configured: true,
    } as never);
    await useDataStore.getState().checkGitHubStar();
    expect(useDataStore.getState().githubStarStatus).toEqual({
      isStarred: true,
      ghConfigured: true,
      isLoading: false,
    });
  });

  it('toggleGitHubStar optimistically flips then confirms from the API', async () => {
    useDataStore.setState({
      githubStarStatus: { isStarred: false, ghConfigured: true, isLoading: false },
    });
    vi.mocked(api.toggleGitHubStar).mockResolvedValue({ is_starred: true } as never);
    await useDataStore.getState().toggleGitHubStar();
    expect(useDataStore.getState().githubStarStatus.isStarred).toBe(true);
    expect(useDataStore.getState().githubStarStatus.isLoading).toBe(false);
  });

  it('toggleGitHubStar reverts isStarred on failure', async () => {
    useDataStore.setState({
      githubStarStatus: { isStarred: false, ghConfigured: true, isLoading: false },
    });
    vi.mocked(api.toggleGitHubStar).mockRejectedValue(new Error('fail'));
    await useDataStore.getState().toggleGitHubStar();
    const s = useDataStore.getState();
    expect(s.githubStarStatus.isStarred).toBe(false);
    expect(s.githubStarStatus.isLoading).toBe(false);
  });

  it('toggleGitHubStar refuses to run when gh is not configured', async () => {
    useDataStore.setState({
      githubStarStatus: { isStarred: null, ghConfigured: false, isLoading: false },
    });
    await useDataStore.getState().toggleGitHubStar();
    expect(api.toggleGitHubStar).not.toHaveBeenCalled();
  });
});

// Sanity: the facade's getState merge relies on the store keeping its action identity.
it('exposes a stable initial action set', () => {
  expect(typeof initial.loadRecipes).toBe('function');
});
