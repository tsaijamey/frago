import { parseFileUrl, type FileLinkTarget } from '../citations';

const SAFE_DATA_IMAGE_RE = /^data:image\/(png|jpe?g|gif|webp|avif|bmp|x-icon|vnd\.microsoft\.icon|svg\+xml);/i;
const EXTERNAL_OR_SPECIAL_SCHEME_RE = /^([a-zA-Z][a-zA-Z0-9+.-]*):/;
const WINDOWS_DRIVE_RE = /^[A-Za-z]:[\\/]/;

function safeDecodeUri(raw: string): string {
  return raw.replace(/(?:%[0-9A-Fa-f]{2})+/g, (seq) => {
    try {
      return decodeURIComponent(seq);
    } catch {
      return seq;
    }
  });
}

/**
 * 获取基准路径所在目录。
 * 若 `basePath` 以 `/` 或 `\` 结尾则视为目录本身；否则取其父目录。
 */
export function dirnameOfBasePath(basePath: string): string {
  const trimmed = basePath.trim();
  if (!trimmed) return '';
  if (trimmed === '/' || /^[A-Za-z]:[\\/]?$/.test(trimmed)) {
    return trimmed.endsWith('\\') ? `${trimmed.slice(0, 2)}/` : trimmed;
  }
  const normalized = trimmed.replace(/\\/g, '/');
  if (normalized.endsWith('/')) {
    return normalized.replace(/\/+$/, '') || '/';
  }
  const idx = normalized.lastIndexOf('/');
  if (idx < 0) return '';
  if (idx === 0) return '/';
  if (/^[A-Za-z]:$/.test(normalized.slice(0, idx))) {
    return `${normalized.slice(0, idx)}/`;
  }
  return normalized.slice(0, idx);
}

/**
 * 合并基准目录与相对路径，折叠 `.` 与 `..`，保留目录末尾斜杠提示。
 */
export function joinAndNormalizePath(baseDir: string, relativePath: string): string {
  const cleanBase = baseDir.replace(/\\/g, '/').replace(/\/+$/, '');
  const hasTrailingSlash = /[\\/]$/.test(relativePath);
  const cleanRel = relativePath.replace(/\\/g, '/');

  let prefix = '';
  let baseRest = cleanBase;
  if (WINDOWS_DRIVE_RE.test(`${cleanBase}/`)) {
    prefix = cleanBase.slice(0, 2);
    baseRest = cleanBase.slice(2);
  } else if (cleanBase.startsWith('/')) {
    prefix = '/';
    baseRest = cleanBase.slice(1);
  }

  const stack: string[] = [];
  for (const seg of baseRest.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (stack.length > 0) stack.pop();
    } else {
      stack.push(seg);
    }
  }

  for (const seg of cleanRel.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (stack.length > 0) stack.pop();
    } else {
      stack.push(seg);
    }
  }

  const joined =
    prefix === '/'
      ? `/${stack.join('/')}`
      : prefix
        ? `${prefix}/${stack.join('/')}`
        : stack.join('/');

  if (hasTrailingSlash && joined && !joined.endsWith('/')) {
    return `${joined}/`;
  }
  return joined || (prefix || '/');
}

function buildInlineFileUrl(absPath: string): string {
  return `/api/file?disposition=inline&path=${encodeURIComponent(absPath)}`;
}

/**
 * 解析 Markdown 图片地址：
 * - `http://`、`https://`、`/api/file?...`、安全 `data:image/*`：原样返回；
 * - `file://` 本地绝对路径：解码并映射为 `/api/file?disposition=inline&path=<encoded>`；
 * - 相对路径（如 `./images/a.png`、`images/a.png`、`../assets/b.svg`）：当提供 `basePath` 时，
 *   按文档所在目录规范化后映射为 `/api/file?disposition=inline&path=<encoded>`；
 * - 危险协议（如 `javascript:`、`vbscript:`、非图片 `data:`）返回空串。
 */
export function resolveMarkdownImageSrc(
  src: string | undefined,
  basePath?: string
): string | undefined {
  if (src === undefined) return undefined;
  const trimmed = src.trim();
  if (!trimmed) return '';

  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  if (trimmed.startsWith('/api/file')) return trimmed;
  if (/^data:/i.test(trimmed)) {
    return SAFE_DATA_IMAGE_RE.test(trimmed) ? trimmed : '';
  }

  if (/^file:\/\//i.test(trimmed)) {
    const target = parseFileUrl(trimmed);
    if (!target?.path) return '';
    return buildInlineFileUrl(target.path);
  }

  // 拦阻未知或危险协议（例如 javascript:, vbscript:）
  const schemeMatch = EXTERNAL_OR_SPECIAL_SCHEME_RE.exec(trimmed);
  if (schemeMatch && !WINDOWS_DRIVE_RE.test(trimmed)) {
    return '';
  }

  // Windows 绝对路径
  if (WINDOWS_DRIVE_RE.test(trimmed)) {
    return buildInlineFileUrl(trimmed);
  }

  // 站点根路径（非相对路径，如 /assets/logo.png）保持原样
  if (trimmed.startsWith('/') || trimmed.startsWith('//')) {
    return trimmed;
  }

  // 相对路径：剥离可选 query/hash 后基于 basePath 目录解析
  if (!basePath) return trimmed;
  const baseDir = dirnameOfBasePath(basePath);
  if (!baseDir) return trimmed;

  const cleanRel = safeDecodeUri(trimmed.split(/[?#]/)[0] ?? '');
  if (!cleanRel) return trimmed;
  const resolved = joinAndNormalizePath(baseDir, cleanRel);
  return buildInlineFileUrl(resolved);
}

/**
 * 解析 Markdown 链接目标：
 * - `file://` 链接：沿用 `parseFileUrl`（含 `#L行号` 解析与分段解码）；
 * - 相对本地文件/目录链接（排除 `http(s)://`、`mailto:`、`#页内锚点`、`javascript:` 等）：
 *   当提供 `basePath` 时，拆出可选 `#L...` 行号锚点并基于文档目录规范化拼出绝对路径；
 * - 其余链接返回 `null`（交由普通链接逻辑处理）。
 */
export function resolveMarkdownLinkTarget(
  href: string | undefined,
  basePath?: string
): FileLinkTarget | null {
  if (!href) return null;
  const trimmed = href.trim();
  if (!trimmed) return null;

  const fileTarget = parseFileUrl(trimmed);
  if (fileTarget) return fileTarget;

  // 纯页内锚点、协议相对 URL、任何外部/特殊协议一律不作为本地相对链接处理
  if (trimmed.startsWith('#') || trimmed.startsWith('//')) return null;
  const schemeMatch = EXTERNAL_OR_SPECIAL_SCHEME_RE.exec(trimmed);
  if (schemeMatch && !WINDOWS_DRIVE_RE.test(trimmed)) {
    return null;
  }

  // 必须提供 basePath 才能把相对路径解析为本地绝对路径
  if (!basePath) return null;
  const baseDir = dirnameOfBasePath(basePath);
  if (!baseDir) return null;

  // 站点绝对路径（如 /files）属于路由或静态路径，不按文档相对路径改写
  if (trimmed.startsWith('/')) return null;

  let rest = trimmed;
  let hash = '';
  const hashIdx = rest.indexOf('#');
  if (hashIdx !== -1) {
    hash = rest.slice(hashIdx + 1);
    rest = rest.slice(0, hashIdx);
  }
  const queryIdx = rest.indexOf('?');
  if (queryIdx !== -1) {
    rest = rest.slice(0, queryIdx);
  }

  const decodedRel = safeDecodeUri(rest).trim();
  if (!decodedRel) return null;

  let line: string | undefined;
  if (hash) {
    const m = /^L?(\d+(?:-L?\d+)?)$/i.exec(hash.trim());
    if (m) line = `L${m[1].toUpperCase()}`;
  }

  const resolvedPath = WINDOWS_DRIVE_RE.test(decodedRel)
    ? decodedRel
    : joinAndNormalizePath(baseDir, decodedRel);

  return line ? { path: resolvedPath, line } : { path: resolvedPath };
}
