/**
 * Pure helper utilities and provider onboarding guides for InitWizardPage.
 *
 * Aligned with 01-config-fields-report.md §3 & §4 (G4, G5, G6).
 * Strictly compliant with public standard network boundary rules.
 */

export interface CleanedApiKeyResult {
  key: string;
  extractedFromText: boolean;
  strippedBearer: boolean;
  trimmedNoise: boolean;
}

/**
 * Clean pasted API key input in real time:
 * 1. Strip surrounding whitespace, newlines, full-width spaces, quotes/backticks.
 * 2. Strip leading "Bearer " prefix (case-insensitive).
 * 3. If user accidentally pasted a multi-line or Chinese instruction block,
 *    extract the first sk-[A-Za-z0-9._-]+ token and flag extractedFromText=true.
 */
export function cleanPastedApiKey(raw: string): CleanedApiKeyResult {
  if (!raw) {
    return { key: '', extractedFromText: false, strippedBearer: false, trimmedNoise: false };
  }

  let value = raw.replace(/[\u3000\u200B-\u200D\uFEFF]/g, ' ').trim();
  let strippedBearer = false;
  let extractedFromText = false;
  let trimmedNoise = value !== raw;

  // Strip surrounding quotes / backticks repeatedly
  const unquoted = value.replace(/^["'`]+|["'`]+$/g, '').trim();
  if (unquoted !== value) {
    value = unquoted;
    trimmedNoise = true;
  }

  // Strip leading "Bearer "
  if (/^bearer\s+/i.test(value)) {
    value = value.replace(/^bearer\s+/i, '').trim();
    strippedBearer = true;
    trimmedNoise = true;
  }

  // Strip quotes again in case of `Bearer "sk-..."`
  const unquotedAfterBearer = value.replace(/^["'`]+|["'`]+$/g, '').trim();
  if (unquotedAfterBearer !== value) {
    value = unquotedAfterBearer;
    trimmedNoise = true;
  }

  // If still contains whitespace, newlines, or non-ASCII (e.g., pasted full paragraph),
  // attempt to extract an sk-... token.
  if (/[\s\u0080-\uFFFF]/.test(value)) {
    const match = value.match(/sk-[A-Za-z0-9._-]{8,}/);
    if (match) {
      value = match[0];
      extractedFromText = true;
      trimmedNoise = true;
    }
  }

  return {
    key: value,
    extractedFromText,
    strippedBearer,
    trimmedNoise,
  };
}

/**
 * Instant local format check for API key input.
 * Returns null if format looks plausible, or 'non_ascii' | 'too_short' warning code.
 */
export function getApiKeyFormatWarning(key: string): 'non_ascii' | 'too_short' | null {
  const trimmed = key.trim();
  if (!trimmed) return null;
  if (/[^\x21-\x7E]/.test(trimmed)) {
    return 'non_ascii';
  }
  if (trimmed.length < 12) {
    return 'too_short';
  }
  return null;
}

/**
 * Instant on-blur validation for custom API URL.
 */
export function getCustomUrlWarning(url: string): 'missing_protocol' | 'trailing_messages' | null {
  const trimmed = url.trim();
  if (!trimmed) return null;
  if (!/^https?:\/\/.+/i.test(trimmed)) {
    return 'missing_protocol';
  }
  if (/\/v1\/messages\/?$/i.test(trimmed)) {
    return 'trailing_messages';
  }
  return null;
}

/**
 * Generate a collision-free profile name from provider id/label.
 */
export function buildUniqueProfileName(baseName: string, existingNames: string[]): string {
  const cleanBase = (baseName || 'ai-provider').trim() || 'ai-provider';
  const taken = new Set(existingNames.map((n) => n.trim().toLowerCase()));
  if (!taken.has(cleanBase.toLowerCase())) {
    return cleanBase;
  }
  let idx = 2;
  while (taken.has(`${cleanBase}-${idx}`.toLowerCase())) {
    idx += 1;
  }
  return `${cleanBase}-${idx}`;
}

export interface ProviderKeyGuide {
  id: string;
  consoleUrl: string;
  consoleLabelZh: string;
  consoleLabelEn: string;
  stepsZh: string[];
  stepsEn: string[];
  noteZh: string;
  noteEn: string;
}

export const PROVIDER_KEY_GUIDES: Record<string, ProviderKeyGuide> = {
  deepseek: {
    id: 'deepseek',
    consoleUrl: 'https://platform.deepseek.com',
    consoleLabelZh: '打开 DeepSeek 开放平台',
    consoleLabelEn: 'Open DeepSeek Platform',
    stepsZh: [
      '用手机号或微信注册并登录 DeepSeek 开放平台。',
      '点击左侧菜单「API keys」→ 点击「创建 API key」，随便命名（如 frago）后确认。',
      '新账户在左侧「充值」页充几元余额（如 10 元）即可开始调用。',
    ],
    stepsEn: [
      'Sign up or log in at platform.deepseek.com.',
      'Open "API keys" on the left menu and click "Create API key" (for example, name it frago).',
      'Top up a small balance under "Top up" if this is a brand-new account.',
    ],
    noteZh: '关闭弹窗后无法再次查看完整密钥，请先复制以 sk- 开头的整串字符贴入上方输入框。',
    noteEn: 'The full sk-... key is shown only once—copy and paste it right away.',
  },
  aliyun: {
    id: 'aliyun',
    consoleUrl: 'https://bailian.console.aliyun.com',
    consoleLabelZh: '打开阿里云百炼控制台',
    consoleLabelEn: 'Open Aliyun Bailian Console',
    stepsZh: [
      '用支付宝或阿里云账号登录阿里云百炼控制台。',
      '首次进入按页面提示点击「开通百炼服务」（通常含新人免费额度）。',
      '点击右上角头像或左侧「密钥管理 (API-KEY)」→ 点击「创建我的 API-KEY」。',
    ],
    stepsEn: [
      'Sign in to the Aliyun Bailian console.',
      'Activate the Bailian service if prompted on first visit.',
      'Go to "API-KEY Management" and click "Create API-KEY".',
    ],
    noteZh: '请复制生成的 sk- 开头字符串，并确认所属空间为「默认业务空间」且账户未欠费。',
    noteEn: 'Copy the sk-... key and make sure your default workspace is active with no overdue balance.',
  },
  kimi: {
    id: 'kimi',
    consoleUrl: 'https://platform.moonshot.cn',
    consoleLabelZh: '打开 Moonshot 开放平台',
    consoleLabelEn: 'Open Moonshot Platform',
    stepsZh: [
      '用手机号登录 Moonshot 开放平台。',
      '点击左侧「API Key 管理」→ 点击「新建」，命名（如 frago）并确认。',
      '在「账户总览 / 充值」确认账户有可用余额。',
    ],
    stepsEn: [
      'Sign in at platform.moonshot.cn.',
      'Open "API Key Management", click "New", name it (e.g. frago), and confirm.',
      'Ensure your account has available balance under Overview / Top up.',
    ],
    noteZh: '复制以 sk- 开头的完整密钥，关闭窗口前立刻粘贴保存。',
    noteEn: 'Copy the full sk-... key before closing the dialog.',
  },
  zhipu: {
    id: 'zhipu',
    consoleUrl: 'https://open.bigmodel.cn',
    consoleLabelZh: '打开智谱开放平台',
    consoleLabelEn: 'Open Zhipu BigModel',
    stepsZh: [
      '用手机号注册并登录智谱开放平台 (BigModel)。',
      '点击右上角头像旁「API 密钥」图标（或左侧「项目管理 → API 密钥」）。',
      '点击「添加新的 API Key」，命名后确认生成。',
    ],
    stepsEn: [
      'Sign up or log in at open.bigmodel.cn.',
      'Click the "API Keys" icon near your avatar (or Project Management → API Keys).',
      'Click "Add new API Key", name it, and confirm.',
    ],
    noteZh: '智谱密钥中间通常带有一个英文句点「.」，请连同句点一起完整复制。',
    noteEn: 'Zhipu keys usually contain a dot "." in the middle—copy the entire string including the dot.',
  },
  openrouter: {
    id: 'openrouter',
    consoleUrl: 'https://openrouter.ai',
    consoleLabelZh: '打开 OpenRouter 官网',
    consoleLabelEn: 'Open OpenRouter',
    stepsZh: [
      '使用邮箱或账号登录 OpenRouter。',
      '点击右上角头像 → 选择「Keys」→ 点击「Create Key」。',
      '命名后点击「Create」；并在「Credits」页确认有可用额度（或选用带 :free 标识的模型）。',
    ],
    stepsEn: [
      'Sign in at openrouter.ai.',
      'Click your avatar → "Keys" → "Create Key".',
      'Name and create the key, then verify you have Credits (or pick a :free model).',
    ],
    noteZh: '请复制以 sk-or-v1- 开头的完整密钥。',
    noteEn: 'Copy the full key starting with sk-or-v1-.',
  },
  minimax: {
    id: 'minimax',
    consoleUrl: 'https://platform.minimaxi.com',
    consoleLabelZh: '打开 MiniMax 开放平台',
    consoleLabelEn: 'Open MiniMax Platform',
    stepsZh: [
      '登录 MiniMax 开放平台。',
      '进入「接口密钥 / API Keys」页面点击创建新密钥。',
      '确认账户余额充足后复制完整密钥贴入上方输入框。',
    ],
    stepsEn: [
      'Sign in at platform.minimaxi.com.',
      'Open API Keys and create a new key.',
      'Confirm your balance is active and paste the full key above.',
    ],
    noteZh: '密钥仅保存在你的电脑本地，可随时在设置页更换。',
    noteEn: 'Your key stays locally on this computer and can be updated anytime in Settings.',
  },
  custom: {
    id: 'custom',
    consoleUrl: '',
    consoleLabelZh: '',
    consoleLabelEn: '',
    stepsZh: [
      '打开你所用 AI 平台的「接口文档 / 快速开始 / 接入 Claude Code」页面。',
      '复制平台提供的接口地址（Base URL / ANTHROPIC_BASE_URL）和准确模型代号（Model ID）。',
      '在平台后台创建一把 API 密钥并粘贴到上方输入框。',
    ],
    stepsEn: [
      'Open your provider documentation ("Quick Start" or "Anthropic / Claude Code API").',
      'Copy the Base URL and exact Model ID into the fields below.',
      'Create an API key in your provider dashboard and paste it above.',
    ],
    noteZh: '建议优先使用服务商提供的 Anthropic 兼容地址（如末尾带 /anthropic），以获得完整能力。',
    noteEn: 'Prefer your provider’s Anthropic-compatible base URL (often ending in /anthropic) for full capability.',
  },
};

export function getProviderKeyGuide(presetId: string): ProviderKeyGuide {
  return (
    PROVIDER_KEY_GUIDES[presetId] ?? {
      id: presetId,
      consoleUrl: '',
      consoleLabelZh: '',
      consoleLabelEn: '',
      stepsZh: [
        '登录对应大模型服务商的官方控制台。',
        '在「API 密钥 / 凭据管理」页面创建一把新密钥并确认账户余额或套餐有效。',
        '复制完整密钥字符串粘贴到上方输入框，点击「测试连接并保存」。',
      ],
      stepsEn: [
        'Sign in to your AI provider’s official console.',
        'Create a new API key under API Keys / Credentials and confirm your plan or balance is active.',
        'Paste the full key above and click "Test & Save".',
      ],
      noteZh: '密钥仅保存在你本机受保护的配置文件中，不会上传到第三方。',
      noteEn: 'Your key is stored locally on this machine only.',
    }
  );
}
