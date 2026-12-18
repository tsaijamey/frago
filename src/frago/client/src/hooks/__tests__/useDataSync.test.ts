import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { MessageType, type WebSocketMessage } from '@/api/websocket';
import { useDataStore } from '@/stores/dataStore';
import { normalizeRecipeItem, type RawRecipeItem } from '@/api/recipeNormalizer';

let capturedOnMessage: ((message: WebSocketMessage) => void) | undefined;

vi.mock('../useWebSocket', () => ({
  useWebSocket: (options: { onMessage?: (message: WebSocketMessage) => void }) => {
    capturedOnMessage = options.onMessage;
    return {
      isConnected: true,
      lastMessage: null,
      connect: vi.fn(),
      disconnect: vi.fn(),
      send: vi.fn(),
    };
  },
}));

import { useDataSync } from '../useDataSync';

describe('useDataSync WebSocket recipe synchronization', () => {
  beforeEach(() => {
    capturedOnMessage = undefined;
    useDataStore.setState({
      recipes: [],
      skills: [],
      communityRecipes: [],
      dataVersion: 0,
      dataInitialized: false,
    });
  });

  it('preserves has_page, title, and folder on DATA_INITIAL push into useDataStore.recipes', () => {
    renderHook(() => useDataSync());
    expect(capturedOnMessage).toBeTypeOf('function');

    const rawRecipes: RawRecipeItem[] = [
      {
        name: 'frago_text_studio',
        title: { 'zh-CN': 'frago Text Studio', en: 'frago Text Studio' },
        folder: 'apps',
        description: 'Interactive text studio',
        category: 'workflow',
        icon: 'file-text',
        tags: ['writing'],
        path: '/recipes/frago_text_studio/recipe.py',
        source: 'User',
        runtime: 'python',
        has_page: true,
      },
      {
        name: 'cli_only_script',
        title: { en: 'CLI Only' },
        folder: null,
        description: 'Script without page',
        category: 'atomic',
        icon: null,
        tags: [],
        path: '/recipes/cli_only_script/recipe.py',
        source: 'System',
        runtime: 'python',
        has_page: false,
      },
    ];

    act(() => {
      capturedOnMessage?.({
        type: MessageType.DATA_INITIAL,
        timestamp: '2026-12-18T07:20:00Z',
        data: {
          version: 20,
          recipes: rawRecipes,
        },
      });
    });

    const state = useDataStore.getState();
    expect(state.dataInitialized).toBe(true);
    expect(state.dataVersion).toBe(20);
    expect(state.recipes).toEqual(rawRecipes.map(normalizeRecipeItem));
    expect(state.recipes[0]).toMatchObject({
      name: 'frago_text_studio',
      title: { 'zh-CN': 'frago Text Studio', en: 'frago Text Studio' },
      folder: 'apps',
      has_page: true,
    });
    expect(state.recipes[1]).toMatchObject({
      name: 'cli_only_script',
      title: { en: 'CLI Only' },
      folder: null,
      has_page: false,
    });
  });

  it('preserves has_page, title, and folder on incremental DATA_RECIPES push without regressing prior store state', () => {
    // Seed store as if HTTP loadRecipes() had already populated UI recipes
    useDataStore.setState({
      recipes: [
        normalizeRecipeItem({
          name: 'frago_text_studio',
          title: { 'zh-CN': 'frago Text Studio', en: 'frago Text Studio' },
          folder: 'apps',
          description: 'Interactive text studio',
          category: 'workflow',
          has_page: true,
        }),
      ],
    });

    renderHook(() => useDataSync());

    const pushedRecipes: RawRecipeItem[] = [
      {
        name: 'frago_text_studio',
        title: { 'zh-CN': 'frago Text Studio', en: 'frago Text Studio' },
        folder: 'apps',
        description: 'Updated text studio',
        category: 'workflow',
        icon: 'sparkles',
        tags: ['writing'],
        path: '/recipes/frago_text_studio/recipe.py',
        source: 'User',
        runtime: 'python',
        has_page: true,
      },
      {
        name: 'a_stock_dma_data_console',
        title: { 'zh-CN': 'A股数据台' },
        description: 'Data console',
        category: 'workflow',
        has_page: true,
      },
      {
        name: 'plain_cli_tool',
        description: 'Plain CLI tool',
        category: 'atomic',
      },
    ];

    act(() => {
      capturedOnMessage?.({
        type: MessageType.DATA_RECIPES,
        timestamp: '2026-12-18T07:20:05Z',
        data: {
          version: 21,
          data: pushedRecipes,
        },
      });
    });

    const recipes = useDataStore.getState().recipes;
    expect(recipes).toHaveLength(3);
    expect(recipes[0]).toMatchObject({
      name: 'frago_text_studio',
      title: { 'zh-CN': 'frago Text Studio', en: 'frago Text Studio' },
      folder: 'apps',
      has_page: true,
    });
    expect(recipes[1]).toMatchObject({
      name: 'a_stock_dma_data_console',
      title: { 'zh-CN': 'A股数据台' },
      folder: null,
      has_page: true,
    });
    expect(recipes[2]).toMatchObject({
      name: 'plain_cli_tool',
      title: {},
      folder: null,
      has_page: false,
    });
  });
});
