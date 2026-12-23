import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import i18n from '@/i18n';
import { useRecipeAppPins } from '@/stores/recipeAppPins';
import RecipeList from '../RecipeList';

const loadRecipes = vi.fn();
const loadCommunityRecipes = vi.fn();
const switchPage = vi.fn();
const showToast = vi.fn();
const getRecipeDetail = vi.fn();
const runRecipe = vi.fn();
const runRecipeAsync = vi.fn();

const mockStoreState = {
  recipes: [
    {
      name: 'daily_brief',
      title: { en: 'Daily Brief', 'zh-CN': '每日简报' },
      description: 'Interactive briefing app',
      category: 'workflow' as const,
      runtime: 'python',
      tags: ['interactive', 'report'],
      has_page: true,
    },
    {
      name: 'fetch_news',
      title: { en: 'Fetch News', 'zh-CN': '抓取新闻' },
      description: 'Atomic fetcher',
      category: 'atomic' as const,
      runtime: 'node',
      tags: ['web'],
    },
  ],
  communityRecipes: [
    {
      name: 'community_demo',
      title: { en: 'Community Demo' },
      description: 'Shared recipe',
      category: 'atomic' as const,
      runtime: 'python',
      tags: [],
      installed: false,
    },
  ],
  loadRecipes,
  loadCommunityRecipes,
  switchPage,
  showToast,
};

vi.mock('@/stores/appStore', () => ({
  useAppStore: (selector?: (s: typeof mockStoreState) => unknown) =>
    selector ? selector(mockStoreState) : mockStoreState,
}));

vi.mock('@/stores/recipeFolders', () => ({
  useRecipeFolders: () => ({
    folders: [],
    error: null,
    trouble: null,
    load: vi.fn(),
    create: vi.fn(),
    rename: vi.fn(),
    remove: vi.fn(),
    assign: vi.fn(),
    clearError: vi.fn(),
  }),
  suggestFolderId: (name: string) => name.toLowerCase(),
}));

vi.mock('@/api', () => ({
  getRecipeDetail: (name: string) => getRecipeDetail(name),
  runRecipe: (name: string, params?: Record<string, unknown>) => runRecipe(name, params),
  runRecipeAsync: (name: string, params?: Record<string, unknown>) => runRecipeAsync(name, params),
  checkGhCli: vi.fn().mockResolvedValue({ installed: true, authenticated: true }),
}));

vi.mock('../CommunityRecipeList', () => ({
  default: ({ search }: { search: string }) => (
    <div data-testid="community-recipe-list">community:{search}</div>
  ),
}));

beforeAll(async () => {
  await i18n.changeLanguage('en');
});

beforeEach(() => {
  vi.clearAllMocks();
  useRecipeAppPins.setState({ pins: ['daily_brief'] });
});

describe('P2-2 Recipes Catalog vs Pinned Apps & Schema Form Modal', () => {
  it('页头提供 Catalog (含 Local/Community) 与 Pinned Apps 顶层分段切换', () => {
    render(<RecipeList />);

    expect(screen.getByTestId('recipes-view-catalog').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('recipe-source-local').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByText('Daily Brief')).toBeTruthy();

    fireEvent.click(screen.getByTestId('recipe-source-community'));
    expect(screen.getByTestId('community-recipe-list')).toBeTruthy();

    fireEvent.click(screen.getByTestId('recipes-view-pinned'));
    expect(screen.getByTestId('recipes-pinned-view')).toBeTruthy();
    expect(screen.getByTestId('pinned-app-daily_brief')).toBeTruthy();
  });
});
