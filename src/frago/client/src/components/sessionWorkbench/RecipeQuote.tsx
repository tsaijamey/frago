/**
 * RecipeQuote — 一枚点名的 `#` 配方引用签（基于 DirectiveQuote 共享组件，与 SkillQuote / EmployeeQuote 同源）。
 */

import { useTranslation } from 'react-i18next';
import DirectiveQuote from './DirectiveQuote';

export interface RecipeQuoteProps {
  name: string;
  title?: string | null;
  hasPage?: boolean;
  description?: string | null;
  onRemove?: () => void;
}

export function RecipeQuote({
  name,
  title,
  hasPage,
  description = '',
  onRemove,
}: RecipeQuoteProps) {
  const { t } = useTranslation();
  const displayTitle = title && title !== name ? title : undefined;
  const badge = hasPage ? t('workbench.recipes.badgeUi') : t('workbench.recipes.badgeCli');
  return (
    <DirectiveQuote
      prefix="#"
      name={name}
      title={displayTitle}
      badge={badge}
      description={description}
      testId="recipe-quote"
      dataAttrKey="data-recipe"
      removeTestId="recipe-quote-remove"
      removeAriaLabel={t('workbench.recipes.remove', { name })}
      onRemove={onRemove}
    />
  );
}

export default RecipeQuote;
