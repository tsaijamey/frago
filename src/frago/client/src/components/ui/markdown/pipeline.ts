import rehypeRaw from 'rehype-raw';
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize';
import remarkGfm from 'remark-gfm';
import type { PluggableList } from 'unified';
import { createRemarkCitationsPlugin, type CiteDefinition } from '../citations';

/** 允许通过 rehype-raw 正常排版的语义 HTML 标签白名单（小写）。 */
const ALLOWED_HTML_TAGS = new Set([
  ...(defaultSchema.tagNames ?? []),
  'details',
  'summary',
  'mark',
  'abbr',
  'dl',
  'dt',
  'dd',
  'kbd',
  'sup',
  'sub',
  'br',
  'div',
  'span',
  'img',
  'figure',
  'figcaption',
  'u',
  's',
  'del',
  'ins',
  'hr',
  'table',
  'thead',
  'tbody',
  'tfoot',
  'tr',
  'th',
  'td',
  'input',
  'frago-cite-span',
  'frago-cite-pill',
  'frago-cite-pending',
]);

/** 必须交给 rehype-raw + rehype-sanitize 彻底剥离（含标签内脚本正文）的危险标签。 */
const DANGEROUS_HTML_TAGS = new Set([
  'script',
  'iframe',
  'object',
  'embed',
  'style',
  'form',
  'svg',
  'math',
  'link',
  'meta',
  'base',
  'applet',
  'frame',
  'frameset',
  'textarea',
  'select',
  'button',
  'option',
  'noscript',
  'template',
]);

interface SimpleMdastNode {
  type: string;
  value?: string;
  children?: SimpleMdastNode[];
}

/**
 * 在进入 rehype-raw 前，将非白名单、非危险标签的裸尖括号（如泛型 `<T>`、`List<String>`、
 * 占位符 `<主体>`）降级为纯文本节点，避免被 HTML 解析器当未知标签吞掉；
 * 危险标签（如 `<script>`、`<iframe>`）保持 html 节点交由 rehype-sanitize 彻底剥离。
 */
export function remarkEscapeNonHtmlTags() {
  return (tree: SimpleMdastNode) => {
    const walk = (node: SimpleMdastNode) => {
      if (!Array.isArray(node.children)) return;
      for (const child of node.children) {
        if (child.type === 'html' && typeof child.value === 'string') {
          const val = child.value.trim();
          if (val.startsWith('<!--')) {
            continue;
          }
          const tagMatch = /^<\/?\s*([A-Za-z][A-Za-z0-9-]*)(?=[\s/>]|$)/.exec(val);
          if (!tagMatch) {
            child.type = 'text';
            continue;
          }
          const tagName = tagMatch[1].toLowerCase();
          if (!ALLOWED_HTML_TAGS.has(tagName) && !DANGEROUS_HTML_TAGS.has(tagName)) {
            child.type = 'text';
            continue;
          }
        } else {
          walk(child);
        }
      }
    };
    walk(tree);
  };
}

const baseAttrs = defaultSchema.attributes ?? {};

export const FRAGO_SANITIZE_SCHEMA = {
  ...defaultSchema,
  tagNames: Array.from(ALLOWED_HTML_TAGS),
  attributes: {
    ...baseAttrs,
    '*': [...(baseAttrs['*'] ?? []), 'align', 'title', 'dir', 'lang'],
    div: [...(baseAttrs.div ?? []), 'align'],
    p: [...(baseAttrs.p ?? []), 'align'],
    h1: [...(baseAttrs.h1 ?? []), 'align'],
    h2: [...(baseAttrs.h2 ?? []), 'align'],
    h3: [...(baseAttrs.h3 ?? []), 'align'],
    h4: [...(baseAttrs.h4 ?? []), 'align'],
    h5: [...(baseAttrs.h5 ?? []), 'align'],
    h6: [...(baseAttrs.h6 ?? []), 'align'],
    th: [...(baseAttrs.th ?? []), 'align'],
    td: [...(baseAttrs.td ?? []), 'align'],
    img: ['src', 'alt', 'title', 'width', 'height', 'align', 'loading'],
    details: ['open'],
    a: ['href', 'title', 'target', 'rel'],
    input: [['type', 'checkbox'], 'checked', 'disabled'],
    'frago-cite-span': ['dataCiteId', 'data-cite-id'],
    'frago-cite-pill': [
      'dataCiteId',
      'dataCiteLabel',
      'dataCiteKind',
      'data-cite-id',
      'data-cite-label',
      'data-cite-kind',
    ],
    'frago-cite-pending': ['dataCitePending', 'data-cite-pending'],
  },
  protocols: {
    ...(defaultSchema.protocols ?? {}),
    href: ['http', 'https', 'mailto', 'file'],
    src: ['http', 'https', 'file', 'data'],
  },
};

export interface MarkdownPipelineOptions {
  definitions: CiteDefinition[];
  streaming: boolean;
  rawSource: string;
}

export function createMarkdownRemarkPlugins(options: MarkdownPipelineOptions): PluggableList {
  return [
    remarkGfm,
    remarkEscapeNonHtmlTags,
    createRemarkCitationsPlugin(options),
  ];
}

export const MARKDOWN_REHYPE_PLUGINS: PluggableList = [
  rehypeRaw,
  [rehypeSanitize, FRAGO_SANITIZE_SCHEMA],
];
