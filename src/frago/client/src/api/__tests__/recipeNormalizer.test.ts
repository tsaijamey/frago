import { describe, expect, it } from 'vitest';
import { normalizeRecipeItem, type RawRecipeItem } from '../recipeNormalizer';

describe('normalizeRecipeItem (shared HTTP + WebSocket recipe truth)', () => {
  it('preserves all 11 RecipeItem fields including has_page, title, and folder', () => {
    const raw: RawRecipeItem = {
      name: 'frago_text_studio',
      title: { 'zh-CN': 'frago Text Studio', en: 'frago Text Studio' },
      folder: 'apps',
      description: 'Interactive text studio',
      category: 'workflow',
      icon: 'file-text',
      tags: ['writing', 'ui'],
      path: '/recipes/frago_text_studio/recipe.py',
      source: 'User',
      runtime: 'python',
      has_page: true,
    };

    expect(normalizeRecipeItem(raw)).toEqual({
      name: 'frago_text_studio',
      title: { 'zh-CN': 'frago Text Studio', en: 'frago Text Studio' },
      folder: 'apps',
      description: 'Interactive text studio',
      category: 'workflow',
      icon: 'file-text',
      tags: ['writing', 'ui'],
      path: '/recipes/frago_text_studio/recipe.py',
      source: 'User',
      runtime: 'python',
      has_page: true,
    });
  });

  it('fills safe defaults for missing or nullable fields without throwing', () => {
    const minimal: RawRecipeItem = {
      name: 'legacy_cli_recipe',
    };

    expect(normalizeRecipeItem(minimal)).toEqual({
      name: 'legacy_cli_recipe',
      title: {},
      folder: null,
      description: null,
      category: 'atomic',
      icon: null,
      tags: [],
      path: null,
      source: null,
      runtime: null,
      has_page: false,
    });
  });

  it('normalizes falsy/null has_page to false and guards malformed title/tags/category', () => {
    const malformed = {
      name: 'malformed_recipe',
      title: null,
      folder: undefined,
      description: null,
      category: '',
      icon: undefined,
      tags: null,
      path: undefined,
      source: undefined,
      runtime: undefined,
      has_page: null,
    } as RawRecipeItem;

    expect(normalizeRecipeItem(malformed)).toEqual({
      name: 'malformed_recipe',
      title: {},
      folder: null,
      description: null,
      category: 'atomic',
      icon: null,
      tags: [],
      path: null,
      source: null,
      runtime: null,
      has_page: false,
    });
  });
});
