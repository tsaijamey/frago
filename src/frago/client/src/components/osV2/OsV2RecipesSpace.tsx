/**
 * OsV2RecipesSpace — Dock 2 配方空间。
 *
 * 100% 复用真实 `RecipeList`、`RecipeDetail` 与 `RecipeAppHost`（常驻保活不卸载 iframe），
 * 顶部展示已钉选配方 App 胶囊（替代原 v1 侧栏 `RecipeAppPinItems`）。
 */

import { useTranslation } from 'react-i18next';
import { AppWindow, LayoutGrid, X } from 'lucide-react';
import { usePageStore } from '@/stores/pageStore';
import { splitRecipeAppId, useRecipeAppPins } from '@/stores/recipeAppPins';
import RecipeList from '@/components/recipes/RecipeList';
import RecipeDetail from '@/components/recipes/RecipeDetail';
import RecipeAppHost from '@/components/recipes/RecipeAppHost';

export default function OsV2RecipesSpace() {
  const { t } = useTranslation();
  const currentPage = usePageStore((s) => s.currentPage);
  const currentRecipeAppId = usePageStore((s) => s.currentRecipeAppId);
  const switchPage = usePageStore((s) => s.switchPage);
  const pins = useRecipeAppPins((s) => s.pins);
  const unpin = useRecipeAppPins((s) => s.unpin);

  const inDetail = currentPage === 'recipe_detail';
  const inApp = currentPage === 'recipe_app';

  return (
    <div className="v2-container--full" data-testid="v2-recipes-space">
      {pins.length > 0 ? (
        <div className="v2-space-bar">
          <div className="v2-pin-strip">
            <button
              type="button"
              className={`v2-pin-chip ${!inApp ? 'active' : ''}`}
              onClick={() => switchPage('recipes')}
            >
              <LayoutGrid size={13} strokeWidth={1.6} />
              <span>{t('osV2.spaces.recipesList')}</span>
            </button>
            {pins.map((id) => {
              const { name, slot } = splitRecipeAppId(id);
              const label = `${name.replace(/_/g, ' ')}${slot ? ` · ${slot}` : ''}`;
              const active = inApp && currentRecipeAppId === id;
              return (
                <span key={id} className={`v2-pin-chip ${active ? 'active' : ''}`}>
                  <button
                    type="button"
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 5,
                      background: 'transparent',
                      border: 'none',
                      color: 'inherit',
                      cursor: 'pointer',
                    }}
                    onClick={() => switchPage('recipe_app', id)}
                  >
                    <AppWindow size={13} strokeWidth={1.6} />
                    <span>{label}</span>
                  </button>
                  <button
                    type="button"
                    aria-label={`${t('recipes.app.unpin')} ${label}`}
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      background: 'transparent',
                      border: 'none',
                      color: 'inherit',
                      cursor: 'pointer',
                      opacity: 0.7,
                    }}
                    onClick={() => {
                      unpin(id);
                      if (active) switchPage('recipes');
                    }}
                  >
                    <X size={11} strokeWidth={1.8} />
                  </button>
                </span>
              );
            })}
          </div>
        </div>
      ) : null}

      <div className="v2-space-host">
        {/* RecipeAppHost 常驻挂载，切回配方清单时不卸载已打开的配方 iframe */}
        <div style={{ display: inApp ? 'flex' : 'none', flex: 1, minHeight: 0, flexDirection: 'column' }}>
          <RecipeAppHost />
        </div>
        {!inApp ? (
          <div style={{ display: 'flex', flex: 1, minHeight: 0, flexDirection: 'column', overflow: 'hidden' }}>
            {inDetail ? <RecipeDetail /> : <RecipeList compactInV2 />}
          </div>
        ) : null}
      </div>
    </div>
  );
}
