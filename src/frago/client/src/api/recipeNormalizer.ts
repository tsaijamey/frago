/**
 * Single source of truth for normalizing raw backend recipe payloads
 * (HTTP `/api/recipes` and WebSocket `data_initial` / `data_recipes`)
 * into the frontend `RecipeItem` contract.
 *
 * Keeping one shared pure function prevents field drift (such as stripping
 * `has_page`, `title`, or `folder`) between HTTP fetches and WebSocket pushes.
 */

import type { RecipeItem } from '@/types/pywebview';

export interface RawRecipeItem {
  name: string;
  title?: Record<string, string> | null;
  folder?: string | null;
  description?: string | null;
  category?: string | null;
  icon?: string | null;
  tags?: string[] | null;
  path?: string | null;
  source?: string | null;
  runtime?: string | null;
  has_page?: boolean | null;
}

export function normalizeRecipeItem(raw: RawRecipeItem): RecipeItem {
  const title =
    raw.title && typeof raw.title === 'object' && !Array.isArray(raw.title)
      ? raw.title
      : {};

  return {
    name: raw.name,
    title,
    folder: raw.folder ?? null,
    description: raw.description ?? null,
    category: (raw.category || 'atomic') as RecipeItem['category'],
    icon: raw.icon ?? null,
    tags: Array.isArray(raw.tags) ? raw.tags : [],
    path: raw.path ?? null,
    source: (raw.source ?? null) as RecipeItem['source'],
    runtime: (raw.runtime ?? null) as RecipeItem['runtime'],
    has_page: Boolean(raw.has_page),
  };
}
