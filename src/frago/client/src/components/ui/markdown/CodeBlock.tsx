import {
  useEffect,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
} from 'react';
import { Check, Copy } from 'lucide-react';
import { useHighlightedHtml } from '@/hooks/useHighlightedHtml';
import MermaidDiagram from '../MermaidDiagram';

interface HastLikeNode {
  tagName?: string;
  value?: unknown;
  properties?: { className?: unknown };
  children?: HastLikeNode[];
}

const PLAIN_TEXT_LANGS = new Set(['', 'text', 'txt', 'plain', 'plaintext']);

function extractCodeChild(node: unknown): HastLikeNode | null {
  const children = (node as HastLikeNode | undefined)?.children;
  if (!Array.isArray(children)) return null;
  for (const child of children) {
    if (child?.tagName === 'code') return child;
  }
  return null;
}

function extractLanguageFromCode(code: HastLikeNode | null): string {
  const classes = code?.properties?.className;
  if (!Array.isArray(classes)) return '';
  for (const cls of classes) {
    if (typeof cls === 'string' && cls.startsWith('language-')) {
      return cls.slice('language-'.length).trim().toLowerCase();
    }
  }
  return '';
}

function extractNodeText(node: unknown): string {
  if (!node || typeof node !== 'object') return '';
  const n = node as HastLikeNode;
  if (typeof n.value === 'string') return n.value;
  if (Array.isArray(n.children)) {
    return n.children.map(extractNodeText).join('');
  }
  return '';
}

/**
 * 统一代码块与 Mermaid 分流组件：
 * - `language-mermaid` 交由 `MermaidDiagram`（双主题、源码切换、复制、下载 SVG、90vw×90vh 全屏弹窗）；
 * - 普通代码块保留右上角一键复制按钮、自动折行防撑破样式，并复用公共 `useHighlightedHtml` 做异步语法着色。
 */
export default function CodeBlockPre({
  children,
  node,
  ...props
}: ComponentPropsWithoutRef<'pre'> & { node?: unknown }) {
  const [copied, setCopied] = useState(false);
  const preRef = useRef<HTMLPreElement>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
      }
    };
  }, []);

  const codeChild = extractCodeChild(node);
  const lang = extractLanguageFromCode(codeChild);
  const isMermaid = lang === 'mermaid';
  const rawCodeText = extractNodeText(codeChild ?? node);
  const shouldHighlight = !isMermaid && !PLAIN_TEXT_LANGS.has(lang);
  const highlightedHtml = useHighlightedHtml(shouldHighlight ? rawCodeText : null, lang);

  if (isMermaid) {
    return <MermaidDiagram source={rawCodeText.trimEnd()} />;
  }

  const handleCopy = () => {
    const raw = rawCodeText || preRef.current?.textContent || '';
    const text = raw.replace(/\r?\n$/, '');
    if (!navigator.clipboard?.writeText) return;
    void navigator.clipboard.writeText(text);
    setCopied(true);
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
    }
    timerRef.current = setTimeout(() => {
      setCopied(false);
      timerRef.current = null;
    }, 2000);
  };

  return (
    <div className="code-block-wrap">
      <button
        type="button"
        className={`code-block-copy${copied ? ' is-copied' : ''}`}
        onClick={handleCopy}
        aria-label={copied ? 'Copied' : 'Copy'}
        title={copied ? 'Copied' : 'Copy'}
        data-testid="code-block-copy"
      >
        {copied ? <Check size={13} /> : <Copy size={13} />}
      </button>
      <pre
        ref={preRef}
        className="code-block min-w-0 max-w-full whitespace-pre-wrap break-words [overflow-wrap:anywhere]"
        {...props}
      >
        {highlightedHtml !== null ? (
          <code
            className={`hljs language-${lang} whitespace-pre-wrap break-words [overflow-wrap:anywhere]`}
            dangerouslySetInnerHTML={{ __html: highlightedHtml }}
          />
        ) : (
          children
        )}
      </pre>
    </div>
  );
}
