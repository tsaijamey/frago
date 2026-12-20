/**
 * 阶段 2 门禁单测：输入框 `#` / `+` 双入口、带界面 vs 纯脚本分流、以及留背影保活浮层隔离。
 */

import { useState } from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { RecipeItem } from '@/types/api';
import PromptComposerBox, { directiveQuery, recipeQuery } from '../PromptComposerBox';
import { filterRecipes } from '../DirectiveMenu';
import SessionRecipeOverlay, { type SessionRecipeOverlayRecord } from '../SessionRecipeOverlay';

const MOCK_RECIPES: RecipeItem[] = [
  {
    name: 'cli_only_helper',
    title: { 'zh-CN': '纯脚本工具', en: 'CLI Helper' },
    folder: null,
    description: 'Command-line only script',
    category: 'atomic',
    icon: null,
    tags: ['cli'],
    path: '/tmp/cli_only_helper',
    source: 'user',
    runtime: 'python',
    has_page: false,
  },
  {
    name: 'frago_text_studio',
    title: { 'zh-CN': '文本工作台', en: 'Text Studio' },
    folder: null,
    description: 'Interactive writing studio',
    category: 'workflow',
    icon: null,
    tags: ['writing'],
    path: '/tmp/frago_text_studio',
    source: 'user',
    runtime: 'python',
    has_page: true,
  },
];

function ComposerHarness({
  initialText = '',
  onOpenRecipeOverlay,
  onAddRecipeSpy,
}: {
  initialText?: string;
  onOpenRecipeOverlay: (recipe: RecipeItem) => void;
  onAddRecipeSpy: (recipe: RecipeItem) => void;
}) {
  const [text, setText] = useState(initialText);
  const [recipes, setRecipes] = useState<RecipeItem[]>([]);
  return (
    <PromptComposerBox
      variant="compact"
      text={text}
      onChangeText={setText}
      skills={[]}
      onAddSkill={vi.fn()}
      onRemoveSkill={vi.fn()}
      recipes={recipes}
      recipesCatalog={MOCK_RECIPES}
      onOpenRecipeOverlay={onOpenRecipeOverlay}
      onAddRecipe={(rec) => {
        onAddRecipeSpy(rec);
        setRecipes((prev) => [...prev, rec]);
      }}
      onRemoveRecipe={(name) => setRecipes((prev) => prev.filter((r) => r.name !== name))}
      onAddFiles={vi.fn()}
      attachCount={0}
      canSubmit={Boolean(text.trim() || recipes.length)}
      onSubmit={vi.fn()}
      submitLabel="发送"
      idPrefix="composer"
    />
  );
}

describe('阶段 2 · 输入框 # / + 双入口与留背影保活浮层', () => {
  it('directiveQuery 与 recipeQuery 准确识别行首或空白后的 #，忽略词内 #fff', () => {
    expect(directiveQuery('#frago')).toEqual({ trigger: '#', start: 0, query: 'frago' });
    expect(recipeQuery('打开 #text')).toEqual({ start: 3, query: 'text' });
    expect(recipeQuery('color:#fff')).toBeNull();

    const ordered = filterRecipes(MOCK_RECIPES, '');
    expect(ordered[0].name).toBe('frago_text_studio');
    expect(ordered[1].name).toBe('cli_only_helper');
  });

  it('空输入框敲 # 选带界面配方直接触发浮层打开，不挂引用签', () => {
    const onOpenOverlay = vi.fn();
    const onAddRecipe = vi.fn();
    render(
      <ComposerHarness
        onOpenRecipeOverlay={onOpenOverlay}
        onAddRecipeSpy={onAddRecipe}
      />
    );

    const ta = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.focus(ta);
    fireEvent.change(ta, { target: { value: '#frago', selectionStart: 6 } });

    const menu = screen.getByTestId('recipe-menu');
    expect(menu).toBeInTheDocument();
    const uiItem = screen.getByRole('option', { name: /frago_text_studio/i });
    fireEvent.mouseDown(uiItem);

    expect(onOpenOverlay).toHaveBeenCalledTimes(1);
    expect(onOpenOverlay.mock.calls[0][0].name).toBe('frago_text_studio');
    expect(onAddRecipe).not.toHaveBeenCalled();
    expect(ta.value).toBe('');
  });

  it('句中敲 # 或选择纯脚本配方自动挂引用签随消息发给代理', () => {
    const onOpenOverlay = vi.fn();
    const onAddRecipe = vi.fn();
    render(
      <ComposerHarness
        initialText="帮我整理 "
        onOpenRecipeOverlay={onOpenOverlay}
        onAddRecipeSpy={onAddRecipe}
      />
    );

    const ta = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.focus(ta);
    fireEvent.change(ta, { target: { value: '帮我整理 #frago', selectionStart: 11 } });

    const uiItem = screen.getByRole('option', { name: /frago_text_studio/i });
    fireEvent.mouseDown(uiItem);

    expect(onOpenOverlay).not.toHaveBeenCalled();
    expect(onAddRecipe).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('recipe-quote')).toHaveAttribute('data-recipe', 'frago_text_studio');
  });

  it('空输入框选纯脚本配方不拉浮层，直接挂引用签', () => {
    const onOpenOverlay = vi.fn();
    const onAddRecipe = vi.fn();
    render(
      <ComposerHarness
        onOpenRecipeOverlay={onOpenOverlay}
        onAddRecipeSpy={onAddRecipe}
      />
    );

    const ta = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.focus(ta);
    fireEvent.change(ta, { target: { value: '#cli', selectionStart: 4 } });

    const cliItem = screen.getByRole('option', { name: /cli_only_helper/i });
    fireEvent.mouseDown(cliItem);

    expect(onOpenOverlay).not.toHaveBeenCalled();
    expect(onAddRecipe).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('recipe-quote')).toHaveAttribute('data-recipe', 'cli_only_helper');
  });

  it('左侧 + 菜单点击「打开配方」自动插入 # 并弹出配方列表', () => {
    const onOpenOverlay = vi.fn();
    const onAddRecipe = vi.fn();
    render(
      <ComposerHarness
        onOpenRecipeOverlay={onOpenOverlay}
        onAddRecipeSpy={onAddRecipe}
      />
    );

    fireEvent.click(screen.getByTestId('composer-pick'));
    expect(screen.getByTestId('composer-plus-menu')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('composer-plus-open-recipe'));

    const ta = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(ta.value).toBe('#');
    expect(screen.getByTestId('recipe-menu')).toBeInTheDocument();
  });

  it('留背影浮层点背影执行保活收起、不卸载 iframe，跨会话按 sessionId 隔离', () => {
    const onMinimize = vi.fn();
    const onClose = vi.fn();
    const recA: SessionRecipeOverlayRecord = {
      sessionId: 'sess-A',
      recipeName: 'frago_text_studio',
      recipeTitle: '文本工作台',
      slot: 'default',
      minimized: false,
      openedAt: Date.now(),
    };
    const recB: SessionRecipeOverlayRecord = {
      sessionId: 'sess-B',
      recipeName: 'astock_trend_grid',
      recipeTitle: '趋势网格',
      slot: 'default',
      minimized: false,
      openedAt: Date.now(),
    };

    const { rerender } = render(
      <>
        <SessionRecipeOverlay
          boundSessionId="sess-A"
          record={recA}
          visible={true}
          sessionRunning={false}
          onMinimize={onMinimize}
          onClose={onClose}
        />
        <SessionRecipeOverlay
          boundSessionId="sess-B"
          record={recB}
          visible={false}
          sessionRunning={false}
          onMinimize={onMinimize}
          onClose={onClose}
        />
      </>
    );

    const overlayA = screen.getByTestId('session-recipe-overlay-sess-A');
    const overlayB = screen.getByTestId('session-recipe-overlay-sess-B');
    expect(overlayA).not.toHaveAttribute('hidden');
    expect(overlayB).toHaveAttribute('hidden');

    // 点外露背影触发保活收起而非销毁
    fireEvent.click(overlayA);
    expect(onMinimize).toHaveBeenCalledWith('sess-A');
    expect(onClose).not.toHaveBeenCalled();

    // 切会话 B：A 隐藏保活、iframe DOM 依然保留，B 呈现
    rerender(
      <>
        <SessionRecipeOverlay
          boundSessionId="sess-A"
          record={recA}
          visible={false}
          sessionRunning={false}
          onMinimize={onMinimize}
          onClose={onClose}
        />
        <SessionRecipeOverlay
          boundSessionId="sess-B"
          record={recB}
          visible={true}
          sessionRunning={true}
          onMinimize={onMinimize}
          onClose={onClose}
        />
      </>
    );
    expect(screen.getByTestId('session-recipe-overlay-sess-A')).toHaveAttribute('hidden');
    expect(screen.getByTestId('session-recipe-overlay-sess-B')).not.toHaveAttribute('hidden');
    expect(screen.getAllByTestId('session-recipe-overlay-iframe')).toHaveLength(2);
  });
});
