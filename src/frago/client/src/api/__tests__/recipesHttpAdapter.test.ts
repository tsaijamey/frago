import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../client', () => ({
  getRecipes: vi.fn(),
  getRecipe: vi.fn(),
}));

vi.mock('../pywebview', () => ({
  getRecipes: vi.fn(),
  refreshRecipes: vi.fn(),
  getRecipeDetail: vi.fn(),
}));

import * as httpApi from '../client';
import * as pywebviewApi from '../pywebview';
import { getApiMode, getRecipeDetail, getRecipes, refreshRecipes } from '../index';

function enterHttpMode() {
  delete (window as unknown as { pywebview?: unknown }).pywebview;
}

function enterPywebviewMode() {
  (window as unknown as { pywebview?: unknown }).pywebview = { api: {} };
}

describe('Recipes unified API HTTP adapter (has_page preservation)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    enterHttpMode();
  });

  afterEach(() => {
    enterHttpMode();
  });

  it('preserves has_page boolean in HTTP mode getRecipes() for UI and CLI recipes', async () => {
    expect(getApiMode()).toBe('http');

    vi.mocked(httpApi.getRecipes).mockResolvedValue([
      {
        name: 'frago_text_studio',
        title: { en: 'Text Studio', zh: '文本工坊' },
        folder: 'writing',
        description: 'Interactive text studio',
        category: 'workflow',
        icon: 'file-text',
        tags: ['writing'],
        path: '/recipes/frago_text_studio/recipe.py',
        source: 'user',
        runtime: 'python',
        has_page: true,
      },
      {
        name: 'cli_only_tool',
        title: { en: 'CLI Tool' },
        folder: null,
        description: 'Pure script recipe',
        category: 'atomic',
        icon: null,
        tags: [],
        path: '/recipes/cli_only_tool/recipe.py',
        source: 'user',
        runtime: 'python',
        has_page: false,
      },
      {
        name: 'legacy_recipe_without_flag',
        title: {},
        folder: null,
        description: null,
        category: 'atomic',
        icon: null,
        tags: [],
        path: null,
        source: null,
        runtime: null,
      },
    ]);

    const result = await getRecipes();

    expect(httpApi.getRecipes).toHaveBeenCalledTimes(1);
    expect(pywebviewApi.getRecipes).not.toHaveBeenCalled();
    expect(result).toHaveLength(3);

    expect(result[0]).toMatchObject({
      name: 'frago_text_studio',
      title: { en: 'Text Studio', zh: '文本工坊' },
      folder: 'writing',
      category: 'workflow',
      has_page: true,
    });
    expect(result[1]).toMatchObject({
      name: 'cli_only_tool',
      has_page: false,
    });
    expect(result[2]).toMatchObject({
      name: 'legacy_recipe_without_flag',
      has_page: false,
    });
  });

  it('preserves has_page when refreshRecipes() runs in HTTP mode', async () => {
    vi.mocked(httpApi.getRecipes).mockResolvedValue([
      {
        name: 'a_stock_dma_data_console',
        title: { zh: 'A股数据台' },
        folder: null,
        description: 'Interactive console',
        category: 'workflow',
        icon: null,
        tags: ['finance'],
        path: '/recipes/a_stock_dma_data_console/recipe.py',
        source: 'user',
        runtime: 'python',
        has_page: true,
      },
    ]);

    const refreshed = await refreshRecipes();

    expect(httpApi.getRecipes).toHaveBeenCalledTimes(1);
    expect(refreshed).toHaveLength(1);
    expect(refreshed[0].has_page).toBe(true);
  });

  it('keeps getRecipeDetail() HTTP mapping consistent on has_page', async () => {
    vi.mocked(httpApi.getRecipe).mockResolvedValue({
      name: 'frago_text_studio',
      title: { en: 'Text Studio' },
      folder: null,
      description: 'Interactive text studio',
      category: 'workflow',
      icon: null,
      tags: [],
      path: '/recipes/frago_text_studio/recipe.py',
      source: 'user',
      runtime: 'python',
      has_page: true,
    });

    const detail = await getRecipeDetail('frago_text_studio');

    expect(httpApi.getRecipe).toHaveBeenCalledWith('frago_text_studio');
    expect(detail.has_page).toBe(true);
  });

  it('delegates directly to pywebviewApi.getRecipes() in pywebview mode', async () => {
    enterPywebviewMode();
    vi.mocked(pywebviewApi.getRecipes).mockResolvedValue([
      {
        name: 'frago_text_studio',
        title: { en: 'Text Studio' },
        folder: null,
        description: null,
        category: 'workflow',
        icon: null,
        tags: [],
        path: null,
        source: 'User',
        runtime: 'python',
        has_page: true,
      },
    ]);

    const result = await getRecipes();

    expect(pywebviewApi.getRecipes).toHaveBeenCalledTimes(1);
    expect(httpApi.getRecipes).not.toHaveBeenCalled();
    expect(result[0].has_page).toBe(true);
  });
});
