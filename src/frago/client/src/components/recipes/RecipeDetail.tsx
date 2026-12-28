import { AlertCircle, AppWindow, Clock, Inbox, WifiOff, type LucideIcon } from 'lucide-react';
import EmptyState from '@/components/ui/EmptyState';
import LoadingSpinner from '@/components/ui/LoadingSpinner';
import type { RecipeDetailLoadErrorKind } from '@/ontology/readonlyProjection';
import { useRecipeAppPins } from '@/stores/recipeAppPins';
import RecipeSecretsModal from './RecipeSecretsModal';
import RecipeOverview from './RecipeOverview';
import RecipeRunPanel from './RecipeRunPanel';
import { useRecipeDetail } from './useRecipeDetail';

interface ErrorPresentation {
  Icon: LucideIcon;
  titleKey: string;
  descriptionKey: string;
  primaryIsRetry: boolean;
}

function getErrorPresentation(kind: RecipeDetailLoadErrorKind | null): ErrorPresentation {
  switch (kind) {
    case 'timeout':
      return {
        Icon: Clock,
        titleKey: 'recipes.loadError.timeoutTitle',
        descriptionKey: 'recipes.loadError.timeoutDesc',
        primaryIsRetry: true,
      };
    case 'server_unreachable':
      return {
        Icon: WifiOff,
        titleKey: 'recipes.loadError.unreachableTitle',
        descriptionKey: 'recipes.loadError.unreachableDesc',
        primaryIsRetry: true,
      };
    case 'load_failed':
      return {
        Icon: AlertCircle,
        titleKey: 'recipes.loadError.failedTitle',
        descriptionKey: 'recipes.loadError.failedDesc',
        primaryIsRetry: true,
      };
    case 'not_found':
    default:
      return {
        Icon: Inbox,
        titleKey: 'recipes.recipeNotExist',
        descriptionKey: 'recipes.loadError.notFoundDesc',
        primaryIsRetry: false,
      };
  }
}

export default function RecipeDetail() {
  const {
    t,
    currentRecipeName,
    switchPage,
    showToast,
    recipe,
    isLoading,
    loadErrorKind,
    retry,
    isRunning,
    formValues,
    validationErrors,
    isInteractiveMode,
    setIsInteractiveMode,
    secretsData,
    showSecretsModal,
    setShowSecretsModal,
    refreshSecrets,
    handleFieldChange,
    handleRun,
  } = useRecipeDetail();

  const errorPresentation = !isLoading && !recipe ? getErrorPresentation(loadErrorKind) : null;

  return (
    /* 外框只留左右与顶上的边距，**不留底边**：底边归滚动区自己，
       否则内容滚到底时会停在一段死白之上，而最后一行仍然贴着滚动区的边。 */
    <div className="flex h-full flex-col gap-4 overflow-hidden px-5 pt-5">
      {/* 返回 + 打开页面。加载态与异常态均保留顶部返回入口，避免慢接口时页内无退出锚点。 */}
      <div className="rd-shell flex shrink-0 items-center justify-between gap-2">
        <button
          type="button"
          className="btn btn-ghost"
          onClick={() => switchPage('recipes')}
        >
          ← {t('recipes.backToRecipeList')}
        </button>
        {recipe?.has_page ? (
          <button
            type="button"
            className="btn btn-secondary flex items-center gap-2"
            onClick={() => {
              // 已经开着就回到那一张（不重新载入），没开着才新 pin 一行
              switchPage('recipe_app', useRecipeAppPins.getState().pin(recipe.name));
            }}
          >
            <AppWindow size={16} />
            {t('recipes.app.open')}
          </button>
        ) : null}
      </div>

      {isLoading ? (
        <div className="flex flex-1 items-center justify-center">
          <LoadingSpinner size="lg" />
        </div>
      ) : !recipe && errorPresentation ? (
        <div className="flex-1 min-h-0" data-testid={`recipe-detail-error-${loadErrorKind ?? 'not_found'}`}>
          <EmptyState
            Icon={errorPresentation.Icon}
            title={t(errorPresentation.titleKey)}
            description={t(errorPresentation.descriptionKey)}
            action={
              <div className="flex items-center justify-center gap-2">
                {errorPresentation.primaryIsRetry && currentRecipeName ? (
                  <>
                    <button
                      type="button"
                      className="btn btn-secondary"
                      onClick={retry}
                    >
                      {t('recipes.loadError.retry')}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => switchPage('recipes')}
                    >
                      {t('recipes.loadError.backToList')}
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      type="button"
                      className="btn btn-secondary"
                      onClick={() => switchPage('recipes')}
                    >
                      {t('recipes.loadError.backToList')}
                    </button>
                    {currentRecipeName ? (
                      <button
                        type="button"
                        className="btn btn-ghost"
                        onClick={retry}
                      >
                        {t('recipes.loadError.retry')}
                      </button>
                    ) : null}
                  </>
                )}
              </div>
            }
          />
        </div>
      ) : recipe ? (
        <>
          {/* Two-column: intro on the left, action/parameters panel on the right */}
          <div className="flex-1 overflow-y-auto pb-10">
            <div className="rd-layout">
              <RecipeOverview recipe={recipe} showToast={showToast} t={t} />
              <RecipeRunPanel
                recipe={recipe}
                secretsData={secretsData}
                formValues={formValues}
                validationErrors={validationErrors}
                isRunning={isRunning}
                isInteractiveMode={isInteractiveMode}
                setIsInteractiveMode={setIsInteractiveMode}
                handleRun={handleRun}
                handleFieldChange={handleFieldChange}
                setShowSecretsModal={setShowSecretsModal}
                t={t}
              />
            </div>
          </div>

          {/* Secrets Configuration Modal */}
          {secretsData && (
            <RecipeSecretsModal
              isOpen={showSecretsModal}
              onClose={() => setShowSecretsModal(false)}
              recipeName={recipe.name}
              secretsData={secretsData}
              onSaved={() => {
                refreshSecrets();
                setShowSecretsModal(false);
                showToast(t('recipes.secretSaved'), 'success');
              }}
            />
          )}
        </>
      ) : null}
    </div>
  );
}
