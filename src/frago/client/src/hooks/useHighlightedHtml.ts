import { useEffect, useState } from 'react';
import {
  MAX_AUTODETECT_CHARS,
  MAX_HIGHLIGHT_CHARS,
  loadHighlighter,
} from '@/utils/codeHighlight';

/**
 * 将代码文本异步语法高亮为可直接注入 `dangerouslySetInnerHTML` 的 HTML 字符串。
 * highlight.js 保证输出中的所有尖括号与 HTML 字符均已转义。
 *
 * 返回 `null` 表示不着色（内容未就绪、超过字符上限或引擎加载失败），调用方回退纯文本。
 */
export function useHighlightedHtml(text: string | null, lang: string): string | null {
  const [html, setHtml] = useState<string | null>(null);
  useEffect(() => {
    if (text === null) {
      setHtml(null);
      return;
    }
    const budget = lang ? MAX_HIGHLIGHT_CHARS : MAX_AUTODETECT_CHARS;
    if (text.length > budget) {
      setHtml(null);
      return;
    }
    let alive = true;
    loadHighlighter()
      .then((hljs) => {
        if (!alive) return;
        if (lang && hljs.getLanguage(lang)) {
          setHtml(hljs.highlight(text, { language: lang }).value);
        } else if (text.length <= MAX_AUTODETECT_CHARS) {
          setHtml(hljs.highlightAuto(text).value);
        } else {
          setHtml(null);
        }
      })
      .catch(() => {
        if (alive) setHtml(null);
      });
    return () => {
      alive = false;
    };
  }, [text, lang]);
  return html;
}
