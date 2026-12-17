/**
 * recipeDomActionBridge — 同源配方页面轻量 DOM 自动化动作桥。
 *
 * 复用 aos 动词语义：cursor / click / scroll / type / overlay / abort，
 * 每步设置 AbortSignal 取消检查点，支持双击 Esc <100ms 亚秒急停。
 */

import type { RecipeUiActionStep } from '@/services/sessionSyncEngine';
import type { SpotlightRectState, VirtualCursorState } from '@/components/shared/VirtualPointerOverlay';

export interface DomActionBridgeCallbacks {
  setCursor: (next: VirtualCursorState) => void;
  setSpotlight: (next: SpotlightRectState | null) => void;
  onRunningChange?: (running: boolean) => void;
}

function sleepWithAbort(ms: number, signal: AbortSignal): Promise<boolean> {
  if (ms <= 0) return Promise.resolve(!signal.aborted);
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve(false);
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve(true);
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve(false);
    };
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

function resolveTargetCoords(
  doc: Document | null,
  step: RecipeUiActionStep
): { el: HTMLElement | null; x: number; y: number; rect?: { x: number; y: number; width: number; height: number } } {
  if (doc && step.selector) {
    try {
      const el = doc.querySelector<HTMLElement>(step.selector);
      if (el) {
        const r = el.getBoundingClientRect();
        const w = r.width || 120;
        const h = r.height || 32;
        return {
          el,
          x: typeof step.x === 'number' ? step.x : Math.round(r.left + w / 2),
          y: typeof step.y === 'number' ? step.y : Math.round(r.top + h / 2),
          rect: { x: Math.round(r.left), y: Math.round(r.top), width: Math.round(w), height: Math.round(h) },
        };
      }
    } catch {
      /* ignore invalid selector */
    }
  }
  const x = typeof step.x === 'number' ? step.x : 160;
  const y = typeof step.y === 'number' ? step.y : 120;
  return {
    el: null,
    x,
    y,
    rect:
      typeof step.width === 'number' && typeof step.height === 'number'
        ? { x, y, width: step.width, height: step.height }
        : undefined,
  };
}

/**
 * 顺序执行一批同源配方 UI 动作，每一步前后强制检查取消令牌。
 * 返回执行完成的步数与是否被中止。
 */
export async function executeRecipeDomActionBatch(
  iframe: HTMLIFrameElement | null,
  actions: RecipeUiActionStep[],
  signal: AbortSignal,
  callbacks: DomActionBridgeCallbacks
): Promise<{ completedSteps: number; aborted: boolean }> {
  if (signal.aborted) {
    callbacks.setCursor({ visible: false, x: 0, y: 0 });
    callbacks.setSpotlight(null);
    return { completedSteps: 0, aborted: true };
  }

  let doc: Document | null = null;
  let win: Window | null = null;
  try {
    doc = iframe?.contentDocument ?? null;
    win = iframe?.contentWindow ?? null;
  } catch {
    doc = null;
    win = null;
  }

  let completedSteps = 0;
  let rippleSeq = 0;
  callbacks.onRunningChange?.(true);

  try {
    for (const step of actions) {
      if (signal.aborted) {
        return { completedSteps, aborted: true };
      }

      if (step.op === 'abort') {
        callbacks.setCursor({ visible: false, x: 0, y: 0 });
        callbacks.setSpotlight(null);
        return { completedSteps, aborted: true };
      }

      const target = resolveTargetCoords(doc, step);

      if (step.op === 'cursor') {
        callbacks.setCursor({ visible: true, x: target.x, y: target.y, clicking: false });
        if (!(await sleepWithAbort(step.delayMs ?? 120, signal))) {
          return { completedSteps, aborted: true };
        }
        completedSteps += 1;
        continue;
      }

      if (step.op === 'click') {
        rippleSeq += 1;
        callbacks.setCursor({
          visible: true,
          x: target.x,
          y: target.y,
          clicking: true,
          rippleSeq,
        });
        if (target.el && typeof target.el.click === 'function') {
          target.el.click();
        }
        if (!(await sleepWithAbort(step.delayMs ?? 140, signal))) {
          return { completedSteps, aborted: true };
        }
        callbacks.setCursor({ visible: true, x: target.x, y: target.y, clicking: false });
        completedSteps += 1;
        continue;
      }

      if (step.op === 'scroll') {
        if (target.el && typeof target.el.scrollIntoView === 'function') {
          target.el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        } else if (win && typeof win.scrollTo === 'function') {
          win.scrollTo({ left: target.x, top: target.y, behavior: 'smooth' });
        }
        if (!(await sleepWithAbort(step.delayMs ?? 120, signal))) {
          return { completedSteps, aborted: true };
        }
        completedSteps += 1;
        continue;
      }

      if (step.op === 'type') {
        callbacks.setCursor({ visible: true, x: target.x, y: target.y, clicking: false });
        if (target.el && typeof step.text === 'string') {
          target.el.focus();
          if (target.el instanceof HTMLInputElement || target.el instanceof HTMLTextAreaElement) {
            target.el.value = step.text;
            target.el.dispatchEvent(new Event('input', { bubbles: true }));
            target.el.dispatchEvent(new Event('change', { bubbles: true }));
          } else if (target.el.isContentEditable) {
            target.el.textContent = step.text;
            target.el.dispatchEvent(new Event('input', { bubbles: true }));
          }
        }
        if (!(await sleepWithAbort(step.delayMs ?? 100, signal))) {
          return { completedSteps, aborted: true };
        }
        completedSteps += 1;
        continue;
      }

      if (step.op === 'overlay') {
        if (step.clear) {
          callbacks.setSpotlight(null);
        } else {
          const box = target.rect ?? {
            x: target.x,
            y: target.y,
            width: step.width ?? 180,
            height: step.height ?? 48,
          };
          callbacks.setSpotlight({
            visible: true,
            x: box.x,
            y: box.y,
            width: box.width,
            height: box.height,
            label: step.label,
          });
        }
        if (!(await sleepWithAbort(step.delayMs ?? 100, signal))) {
          return { completedSteps, aborted: true };
        }
        completedSteps += 1;
      }
    }
    return { completedSteps, aborted: signal.aborted };
  } finally {
    callbacks.onRunningChange?.(false);
    if (signal.aborted) {
      callbacks.setCursor({ visible: false, x: 0, y: 0 });
      callbacks.setSpotlight(null);
    }
  }
}
