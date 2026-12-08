/**
 * InitWizardPage — 面向零先验普通用户的单页首次快速设置向导 (#setup)。
 *
 * 严格遵循 01-config-fields-report.md（G1–G6）：
 * - G1：切换语言仅改前端内存态，直到测试通过并保存（或二次确认跳过）才落盘 gui_config.json；
 * - G2：提交前必须通过 POST /api/settings/profiles/test 只读实测连通，失败绝不落盘，展示 6 类人话诊断与行动按钮；
 * - G4：最小用户输入收口——裸机隐藏 Official Tab、隐藏连接档案名、隐藏非 Codex 的 Responses 字段、移除 3 个角色复选框、收口为单一语言切换；
 * - G5：内嵌「如何获取密钥？」3 步折叠抽屉、智能粘贴清洗（去空白/引号/Bearer/提取 sk-）、严格遵守公开标准网络合规边界；
 * - G6：裸机点击「暂不配置」需二次确认，进入工作台后顶部展示可直达配置的醒目提示条。
 */

import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Check,
  AlertTriangle,
  Loader2,
  Eye,
  EyeOff,
  ChevronDown,
  ChevronUp,
  Sparkles,
  HelpCircle,
  ExternalLink,
  RefreshCw,
} from 'lucide-react';
import PageHeader from '@/components/layout/PageHeader';
import { useAppStore } from '@/stores/appStore';
import { usePageStore } from '@/stores/pageStore';
import type { Language } from '@/types/pywebview';
import {
  bindRole,
  createProfile,
  getCliAgentsStatus,
  getEndpointPresets,
  getProfiles,
  markInitComplete,
  setHookReviewEnabled,
  testProfile,
  type CliAgentClientStatus,
  type EndpointPreset,
  type TestProfileResponse,
} from '@/api/client';
import {
  buildUniqueProfileName,
  cleanPastedApiKey,
  getApiKeyFormatWarning,
  getCustomUrlWarning,
  getProviderKeyGuide,
} from './setupHelpers';

interface InitWizardPageProps {
  onComplete: () => void;
}

type ConnectionMode = 'endpoint' | 'official';

interface BuiltinPresetFallback {
  id: string;
  display_name: string;
  base_url: string;
  default_model: string;
  responses_url: string | null;
  responses_models: string[];
}

const FALLBACK_PRESETS: BuiltinPresetFallback[] = [
  {
    id: 'deepseek',
    display_name: 'DeepSeek (deepseek-chat)',
    base_url: 'https://api.deepseek.com/anthropic',
    default_model: 'deepseek-chat',
    responses_url: 'https://api.deepseek.com',
    responses_models: ['deepseek-v4-flash'],
  },
  {
    id: 'aliyun',
    display_name: 'Aliyun Bailian (qwen3-max)',
    base_url: 'https://dashscope.aliyuncs.com/apps/anthropic',
    default_model: 'qwen3-max',
    responses_url: null,
    responses_models: [],
  },
  {
    id: 'kimi',
    display_name: 'Kimi K2 (kimi-k2-turbo-preview)',
    base_url: 'https://api.moonshot.cn/anthropic',
    default_model: 'kimi-k2-turbo-preview',
    responses_url: null,
    responses_models: [],
  },
  {
    id: 'zhipu',
    display_name: 'Zhipu BigModel (glm-4.5)',
    base_url: 'https://open.bigmodel.cn/api/anthropic',
    default_model: 'glm-4.5',
    responses_url: null,
    responses_models: [],
  },
  {
    id: 'openrouter',
    display_name: 'OpenRouter (anthropic/claude-sonnet-4)',
    base_url: 'https://openrouter.ai/api',
    default_model: 'anthropic/claude-sonnet-4',
    responses_url: null,
    responses_models: [],
  },
  {
    id: 'volcengine_plan',
    display_name: 'Volcengine Ark Agent Plan',
    base_url: 'https://ark.cn-beijing.volces.com/api/plan',
    default_model: 'ark-code-latest',
    responses_url: 'https://ark.cn-beijing.volces.com/api/plan/v3',
    responses_models: ['ark-code-latest'],
  },
];

export function InitWizardPage({ onComplete }: InitWizardPageProps) {
  const { t, i18n } = useTranslation();
  const { config, updateConfig, showToast } = useAppStore();
  const switchPage = usePageStore((s) => s.switchPage);

  const detectedLang: Language = i18n.language?.startsWith('zh') ? 'zh' : 'en';
  const [selectedLang, setSelectedLang] = useState<Language>(
    (config?.language as Language) || detectedLang
  );

  useEffect(() => {
    if (config?.language === 'zh' || config?.language === 'en') {
      setSelectedLang(config.language);
    }
  }, [config?.language]);

  const isZh = selectedLang === 'zh';

  const [mode, setMode] = useState<ConnectionMode>('endpoint');
  const [presets, setPresets] = useState<EndpointPreset[]>(FALLBACK_PRESETS as EndpointPreset[]);
  const [cliAgents, setCliAgents] = useState<CliAgentClientStatus[]>([]);
  const [presetId, setPresetId] = useState<string>('deepseek');
  const [apiKey, setApiKey] = useState<string>('');
  const [showApiKey, setShowApiKey] = useState<boolean>(false);
  const [showKeyGuide, setShowKeyGuide] = useState<boolean>(false);
  const [pasteNotice, setPasteNotice] = useState<string | null>(null);
  const [showAdvanced, setShowAdvanced] = useState<boolean>(false);
  const [anthropicUrl, setAnthropicUrl] = useState<string>('https://api.deepseek.com/anthropic');
  const [defaultModel, setDefaultModel] = useState<string>('deepseek-chat');
  const [responsesUrl, setResponsesUrl] = useState<string>('https://api.deepseek.com');
  const [responsesModel, setResponsesModel] = useState<string>('deepseek-v4-flash');
  const [urlWarning, setUrlWarning] = useState<'missing_protocol' | 'trailing_messages' | null>(
    null
  );

  const [submitting, setSubmitting] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [diagnostic, setDiagnostic] = useState<TestProfileResponse | null>(null);
  const [showSkipConfirm, setShowSkipConfirm] = useState<boolean>(false);

  const apiKeyInputRef = useRef<HTMLInputElement | null>(null);
  const urlInputRef = useRef<HTMLInputElement | null>(null);
  const modelInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    let alive = true;
    getEndpointPresets()
      .then((res) => {
        if (!alive || !res.presets?.length) return;
        setPresets(res.presets);
        const ds = res.presets.find((p) => p.id === 'deepseek') ?? res.presets[0];
        if (ds) {
          setPresetId(ds.id);
          setAnthropicUrl(ds.base_url);
          setDefaultModel(ds.default_model);
          setResponsesUrl(ds.responses_url || '');
          setResponsesModel(ds.responses_models?.[0] || '');
        }
      })
      .catch(() => {});

    getCliAgentsStatus()
      .then((res) => {
        if (alive && res.agents) setCliAgents(res.agents);
      })
      .catch(() => {});

    return () => {
      alive = false;
    };
  }, []);

  const installedClis = cliAgents.filter((a) => a.installed);
  const isBare = installedClis.length === 0;
  const hasCodex = installedClis.some((a) => a.agent_type === 'codex');

  // G4: Bare machine never stays on official mode
  useEffect(() => {
    if (isBare && mode === 'official') {
      setMode('endpoint');
    }
  }, [isBare, mode]);

  const currentPreset = presets.find((p) => p.id === presetId);
  const currentGuide = getProviderKeyGuide(presetId);
  const keyFormatWarning = getApiKeyFormatWarning(apiKey);

  const getPresetDisplayLabel = (preset: { id: string; display_name: string }): string => {
    const key = `setupWizard.presets.${preset.id}`;
    const translated = t(key, { defaultValue: '' });
    return translated || preset.display_name;
  };

  const handlePresetChange = (nextId: string) => {
    setPresetId(nextId);
    setError(null);
    setDiagnostic(null);
    setUrlWarning(null);
    if (nextId === 'custom') {
      setAnthropicUrl('');
      setDefaultModel('');
      setResponsesUrl('');
      setResponsesModel('');
      setShowAdvanced(true);
      return;
    }
    const found = presets.find((p) => p.id === nextId);
    if (found) {
      setAnthropicUrl(found.base_url);
      setDefaultModel(found.default_model);
      setResponsesUrl(found.responses_url || '');
      setResponsesModel(found.responses_models?.[0] || found.default_model || '');
    }
    setShowAdvanced(false);
  };

  // G1: Memory-only language switch. Never writes gui_config.json before submit/confirm.
  const handleLanguageChange = (nextLang: Language) => {
    setSelectedLang(nextLang);
    void i18n.changeLanguage(nextLang);
  };

  // G5: Smart paste cleaning on paste / input
  const applySmartKeyInput = (raw: string) => {
    const cleaned = cleanPastedApiKey(raw);
    setApiKey(cleaned.key);
    if (error) setError(null);
    if (diagnostic) setDiagnostic(null);
    if (cleaned.extractedFromText) {
      setPasteNotice(t('setupWizard.keyExtractedNotice'));
    } else if (cleaned.strippedBearer) {
      setPasteNotice(t('setupWizard.keyCleanedBearerNotice'));
    } else {
      setPasteNotice(null);
    }
  };

  const persistGuiConfig = async () => {
    try {
      localStorage.setItem('language', selectedLang);
    } catch {
      // ignore storage errors
    }
    try {
      await updateConfig({
        language: selectedLang,
        agent_language: '',
      });
    } catch {
      // Non-fatal; continue setup completion
    }
  };

  const executeSkip = async () => {
    setSubmitting(true);
    setError(null);
    setDiagnostic(null);
    try {
      await persistGuiConfig();
      await markInitComplete();
      onComplete();
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : t('setupWizard.errorSkipFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  // G6: Bare machine requires secondary confirmation before skipping
  const handleSkipClick = () => {
    if (isBare) {
      setShowSkipConfirm(true);
      return;
    }
    void executeSkip();
  };

  const handleOpenSettings = async () => {
    await executeSkip();
    switchPage('settings');
  };

  const handleSaveAndEnter = async () => {
    const cleaned = cleanPastedApiKey(apiKey);
    const trimmedKey = cleaned.key;
    if (trimmedKey !== apiKey) {
      setApiKey(trimmedKey);
    }

    if (mode === 'endpoint' && !trimmedKey) {
      setError(t('setupWizard.errorEmptyApiKey'));
      return;
    }

    setSubmitting(true);
    setError(null);
    setDiagnostic(null);
    try {
      // G2: In API key mode, strictly test connectivity BEFORE writing any config file
      if (mode === 'endpoint') {
        const probeRes = await testProfile({
          endpoint_type: presetId,
          api_key: trimmedKey,
          url: anthropicUrl.trim() || null,
          default_model: defaultModel.trim() || null,
        });

        if (!probeRes.ok) {
          setDiagnostic(probeRes);
          return;
        }

        // Probe succeeded -> atomically persist profile, bindings, gui_config, and init_completed
        const existingRes = await getProfiles().catch(() => ({
          profiles: [],
          active_profile_id: null,
          active_targets: [],
          worker_profile_id: null,
        }));
        const existingNames = (existingRes.profiles || []).map((p) => p.name);
        const autoProfileName = buildUniqueProfileName(presetId || 'deepseek', existingNames);

        const channels =
          hasCodex && responsesUrl.trim()
            ? [
                {
                  protocol: 'responses',
                  url: responsesUrl.trim(),
                  models: responsesModel.trim() ? [responsesModel.trim()] : [],
                },
              ]
            : [];

        const createRes = await createProfile({
          name: autoProfileName,
          kind: 'endpoint',
          endpoint_type: presetId,
          api_key: trimmedKey,
          url: anthropicUrl.trim() || null,
          default_model: defaultModel.trim() || null,
          channels,
        });

        if (createRes.status === 'error') {
          throw new Error(createRes.error || t('setupWizard.errorCreateProfile'));
        }

        // Resolve created profile ID and auto-bind all built-in roles
        const listRes = await getProfiles();
        const targetProfile =
          listRes.profiles.find((p) => p.name === autoProfileName) ??
          listRes.profiles[listRes.profiles.length - 1];

        if (targetProfile) {
          await Promise.all([
            bindRole('lightagent', targetProfile.id),
            bindRole('observer', targetProfile.id),
            bindRole('coreagent', targetProfile.id),
            bindRole('worker', targetProfile.id),
            setHookReviewEnabled(true),
          ]);
        }
      }

      // Persist GUI language & mark init_completed = true only after probe + profile succeed
      await persistGuiConfig();
      await markInitComplete();
      showToast?.(t('setupWizard.toastSaved'), 'success');
      onComplete();
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : t('setupWizard.errorSaveFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  const openExternalUrl = (url: string) => {
    if (!url) return;
    window.open(url, '_blank', 'noopener,noreferrer');
  };

  const renderDiagnosticActions = (diag: TestProfileResponse) => {
    const code = diag.error_code;
    const btnCls =
      'inline-flex items-center gap-1 rounded-[5px] border border-[var(--border-color)] bg-[var(--bg-subtle)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)]';

    if (code === 'invalid_key_format') {
      return (
        <>
          <button
            type="button"
            className={btnCls}
            onClick={() => {
              setApiKey('');
              setDiagnostic(null);
              apiKeyInputRef.current?.focus();
            }}
          >
            {t('setupWizard.diagActionRepaste')}
          </button>
          <button type="button" className={btnCls} onClick={() => setShowKeyGuide(true)}>
            {t('setupWizard.diagActionViewGuide')}
          </button>
        </>
      );
    }
    if (code === 'invalid_api_key') {
      return (
        <>
          {currentGuide.consoleUrl && (
            <button
              type="button"
              className={btnCls}
              onClick={() => openExternalUrl(currentGuide.consoleUrl)}
            >
              <ExternalLink size={11} />
              {t('setupWizard.diagActionRegenerateKey')}
            </button>
          )}
          <button
            type="button"
            className={btnCls}
            onClick={() => {
              setShowApiKey(true);
              apiKeyInputRef.current?.focus();
            }}
          >
            {t('setupWizard.diagActionCheckKey')}
          </button>
        </>
      );
    }
    if (code === 'insufficient_balance') {
      return (
        <>
          {currentGuide.consoleUrl && (
            <button
              type="button"
              className={btnCls}
              onClick={() => openExternalUrl(currentGuide.consoleUrl)}
            >
              <ExternalLink size={11} />
              {t('setupWizard.diagActionTopUp')}
            </button>
          )}
          <button type="button" className={btnCls} onClick={() => void handleSaveAndEnter()}>
            <RefreshCw size={11} />
            {t('setupWizard.diagActionRetryAfterTopUp')}
          </button>
        </>
      );
    }
    if (code === 'invalid_url') {
      return (
        <>
          {currentPreset && (
            <button
              type="button"
              className={btnCls}
              onClick={() => {
                setAnthropicUrl(currentPreset.base_url);
                setDiagnostic(null);
                setUrlWarning(null);
              }}
            >
              {t('setupWizard.diagActionRestoreUrl')}
            </button>
          )}
          <button
            type="button"
            className={btnCls}
            onClick={() => {
              setShowAdvanced(true);
              setTimeout(() => urlInputRef.current?.focus(), 0);
            }}
          >
            {t('setupWizard.diagActionCheckUrl')}
          </button>
        </>
      );
    }
    if (code === 'model_not_found') {
      return (
        <>
          {currentPreset && (
            <button
              type="button"
              className={btnCls}
              onClick={() => {
                setDefaultModel(currentPreset.default_model);
                setDiagnostic(null);
              }}
            >
              {t('setupWizard.diagActionRestoreModel')}
            </button>
          )}
          <button
            type="button"
            className={btnCls}
            onClick={() => {
              setShowAdvanced(true);
              setTimeout(() => modelInputRef.current?.focus(), 0);
            }}
          >
            {t('setupWizard.diagActionEditModel')}
          </button>
        </>
      );
    }
    return (
      <>
        <button type="button" className={btnCls} onClick={() => void handleSaveAndEnter()}>
          <RefreshCw size={11} />
          {t('setupWizard.diagActionRetry')}
        </button>
        {currentGuide.consoleUrl && (
          <button
            type="button"
            className={btnCls}
            onClick={() => openExternalUrl(currentGuide.consoleUrl)}
          >
            <ExternalLink size={11} />
            {t('setupWizard.diagActionOpenWebsite')}
          </button>
        )}
      </>
    );
  };

  const inputCls = 'init-field font-mono';
  const selectCls = 'init-field';

  return (
    <div className="flex h-full min-h-0 flex-col bg-[var(--bg-primary)] text-[var(--text-primary)]">
      <PageHeader
        title={t('setupWizard.pageTitle')}
        meta={t('setupWizard.pageSubtitle')}
        secondary={
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleOpenSettings}
              disabled={submitting}
              className="rounded-[6px] px-2.5 py-1 text-[12px] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
            >
              {t('setupWizard.openSettings')}
            </button>
          </div>
        }
      />

      <div className="flex-1 overflow-y-auto px-7 py-4">
        <div className="mx-auto max-w-[680px]" data-testid="setup-container">
          {/* Section Header */}
          <div className="mb-3">
            <p className="text-[13px] leading-[1.6] text-[var(--text-secondary)]">
              {t('setupWizard.introDesc')}
            </p>
          </div>

          {/* Environment Readiness Strip */}
          <div
            data-testid="setup-env-strip"
            className="ui-bezel-card init-card init-env-strip mb-3 flex flex-wrap items-center justify-between gap-3 text-[12px]"
          >
            <div className="flex min-w-0 items-center gap-2 text-[var(--text-secondary)]">
              <Sparkles size={14} className="shrink-0 text-[var(--accent-primary)]" />
              <span>
                {isBare
                  ? t('setupWizard.envCoreReady')
                  : t('setupWizard.envClisDetected', {
                      clis: installedClis.map((c) => c.display_name).join('、'),
                    })}
              </span>
            </div>
          </div>

          {/* Card 1: Single Language Switch (G4: AI reply follows interface language by default) */}
          <div data-testid="setup-card-appearance" className="ui-bezel-card init-card mb-3">
            <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-[13px] font-semibold text-[var(--text-primary)]">
                {t('setupWizard.card1Title')}
              </h3>
              <span className="text-[12px] text-[var(--text-muted)]">
                {t('setupWizard.card1Hint')}
              </span>
            </div>
            <div className="flex flex-col gap-1.5">
              <div className="flex flex-wrap items-center gap-2">
                <label
                  htmlFor="setup-lang-select"
                  className="text-[12px] font-medium text-[var(--text-secondary)]"
                >
                  {t('setupWizard.interfaceLangLabel')}
                </label>
                <select
                  id="setup-lang-select"
                  data-testid="setup-lang-select"
                  value={selectedLang}
                  onChange={(e) => handleLanguageChange(e.target.value as Language)}
                  className={`${selectCls} max-w-[240px]`}
                >
                  <option value="zh">{t('setupWizard.interfaceLangZh')}</option>
                  <option value="en">{t('setupWizard.interfaceLangEn')}</option>
                </select>
              </div>
              <p className="text-[11px] text-[var(--text-muted)]">
                {t('setupWizard.langAutoFollowNote')}
              </p>
            </div>
          </div>

          {/* Card 2: Connect AI Model */}
          <div data-testid="setup-card-connection" className="ui-bezel-card init-card mb-3">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-[13px] font-semibold text-[var(--text-primary)]">
                  {t('setupWizard.card2Title')}
                </h3>
                <div className="mt-0.5 text-[12px] text-[var(--text-muted)]">
                  {t('setupWizard.card2Subtitle')}
                </div>
              </div>
              {/* G4: Only show Official CLI tab when external CLIs are installed */}
              {!isBare && (
                <div role="tablist" className="ui-seg-group">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={mode === 'endpoint'}
                    data-testid="setup-mode-endpoint"
                    onClick={() => {
                      setMode('endpoint');
                      setError(null);
                      setDiagnostic(null);
                    }}
                    className={`ui-seg-pill ${mode === 'endpoint' ? 'ui-seg-pill--active' : ''}`}
                  >
                    {t('setupWizard.modeEndpoint')}
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={mode === 'official'}
                    data-testid="setup-mode-official"
                    onClick={() => {
                      setMode('official');
                      setError(null);
                      setDiagnostic(null);
                    }}
                    className={`ui-seg-pill ${mode === 'official' ? 'ui-seg-pill--active' : ''}`}
                  >
                    {t('setupWizard.modeOfficial')}
                  </button>
                </div>
              )}
            </div>

            {mode === 'official' && !isBare ? (
              <div className="divide-y divide-[var(--border-subtle)]">
                <div className="flex items-center justify-between gap-3 py-2.5">
                  <div>
                    <div className="text-[13px] font-medium text-[var(--text-primary)]">
                      {t('setupWizard.officialMainTitle')}
                    </div>
                    <div className="mt-0.5 text-[12px] leading-[1.5] text-[var(--text-muted)]">
                      {t('setupWizard.officialMainDesc')}
                    </div>
                  </div>
                  <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-2.5 py-0.5 text-[11px] text-[var(--text-secondary)]">
                    <Check size={12} />
                    {t('setupWizard.officialMainBadge')}
                  </span>
                </div>
                <div className="flex items-center justify-between gap-3 pt-2.5 pb-1">
                  <div>
                    <div className="text-[13px] font-medium text-[var(--text-primary)]">
                      {t('setupWizard.officialCoreTitle')}
                    </div>
                    <div className="mt-0.5 text-[12px] leading-[1.5] text-[var(--text-muted)]">
                      {t('setupWizard.officialCoreDesc')}
                    </div>
                  </div>
                  <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-[rgba(245,158,11,0.3)] bg-[rgba(245,158,11,0.1)] px-2.5 py-0.5 text-[11px] text-[var(--accent-warning)]">
                    <AlertTriangle size={12} />
                    {t('setupWizard.officialCoreBadge')}
                  </span>
                </div>
              </div>
            ) : (
              <div>
                {/* Primary 2-column row: Provider Preset + API Key */}
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="setup-preset-select"
                      className="text-[12px] font-medium text-[var(--text-secondary)]"
                    >
                      {t('setupWizard.presetLabel')}
                    </label>
                    <select
                      id="setup-preset-select"
                      data-testid="setup-preset-select"
                      value={presetId}
                      onChange={(e) => handlePresetChange(e.target.value)}
                      className={selectCls}
                    >
                      {presets.map((p) => (
                        <option key={p.id} value={p.id}>
                          {getPresetDisplayLabel(p)}
                        </option>
                      ))}
                      <option value="custom">{t('setupWizard.presets.custom')}</option>
                    </select>
                  </div>

                  <div className="flex flex-col gap-1">
                    <div className="flex items-center justify-between gap-2">
                      <label
                        htmlFor="setup-api-key"
                        className="text-[12px] font-medium text-[var(--text-secondary)]"
                      >
                        {t('setupWizard.apiKeyLabel')}
                      </label>
                      <button
                        type="button"
                        data-testid="setup-key-guide-toggle"
                        aria-expanded={showKeyGuide}
                        onClick={() => setShowKeyGuide((prev) => !prev)}
                        className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--accent-primary)] hover:underline"
                      >
                        <HelpCircle size={12} />
                        <span>
                          {showKeyGuide
                            ? t('setupWizard.hideKeyGuide')
                            : t('setupWizard.howToGetKey')}
                        </span>
                      </button>
                    </div>
                    <div className="relative flex items-center">
                      <input
                        ref={apiKeyInputRef}
                        id="setup-api-key"
                        data-testid="setup-api-key"
                        type={showApiKey ? 'text' : 'password'}
                        value={apiKey}
                        onPaste={(e) => {
                          const pasted = e.clipboardData?.getData('text');
                          if (pasted) {
                            e.preventDefault();
                            applySmartKeyInput(pasted);
                          }
                        }}
                        onChange={(e) => applySmartKeyInput(e.target.value)}
                        placeholder={t('setupWizard.apiKeyPlaceholder')}
                        className={`${inputCls} pr-8 font-mono`}
                      />
                      <button
                        type="button"
                        data-testid="setup-toggle-apikey-visibility"
                        aria-label={
                          showApiKey ? t('setupWizard.hideApiKey') : t('setupWizard.showApiKey')
                        }
                        title={
                          showApiKey ? t('setupWizard.hideApiKey') : t('setupWizard.showApiKey')
                        }
                        onClick={() => setShowApiKey((prev) => !prev)}
                        className="absolute right-2 inline-flex items-center justify-center text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                      >
                        {showApiKey ? <EyeOff size={14} /> : <Eye size={14} />}
                      </button>
                    </div>
                  </div>
                </div>

                {/* Preset auto-fill reassurance hint */}
                {presetId !== 'custom' && (
                  <p className="mt-2 text-[11px] text-[var(--text-muted)]">
                    {t('setupWizard.presetAutoFillHint')}
                  </p>
                )}

                {/* G5: Smart paste notice */}
                {pasteNotice && (
                  <div
                    data-testid="setup-paste-notice"
                    className="mt-2 rounded-[5px] border border-[rgba(59,130,246,0.3)] bg-[rgba(59,130,246,0.08)] px-2.5 py-1.5 text-[11px] text-[var(--text-secondary)]"
                  >
                    {pasteNotice}
                  </div>
                )}

                {/* G5: Instant key format warning */}
                {keyFormatWarning && (
                  <div
                    data-testid="setup-key-format-warning"
                    className="mt-2 flex items-center gap-1.5 rounded-[5px] border border-[rgba(245,158,11,0.35)] bg-[rgba(245,158,11,0.1)] px-2.5 py-1.5 text-[11px] text-[var(--accent-warning)]"
                  >
                    <AlertTriangle size={12} className="shrink-0" />
                    <span>
                      {keyFormatWarning === 'non_ascii'
                        ? t('setupWizard.keyFormatWarnNonAscii')
                        : t('setupWizard.keyFormatWarnTooShort')}
                    </span>
                  </div>
                )}

                {/* G5: Collapsible "How to get a key?" onboarding drawer */}
                {showKeyGuide && (
                  <div
                    data-testid="setup-key-guide-drawer"
                    className="mt-2.5 rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-3 text-[12px]"
                  >
                    <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-[var(--text-primary)]">
                        {t('setupWizard.keyGuideTitle')}
                      </span>
                      {currentGuide.consoleUrl && (
                        <a
                          href={currentGuide.consoleUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          data-testid="setup-key-guide-link"
                          className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--accent-primary)] hover:underline"
                        >
                          <span>
                            {isZh ? currentGuide.consoleLabelZh : currentGuide.consoleLabelEn}
                          </span>
                          <ExternalLink size={11} />
                        </a>
                      )}
                    </div>
                    <ol className="list-decimal space-y-1 pl-4 text-[11px] leading-[1.55] text-[var(--text-secondary)]">
                      {(isZh ? currentGuide.stepsZh : currentGuide.stepsEn).map((step, idx) => (
                        <li key={idx}>{step}</li>
                      ))}
                    </ol>
                    <p className="mt-2 text-[11px] text-[var(--text-muted)]">
                      {isZh ? currentGuide.noteZh : currentGuide.noteEn}
                    </p>
                  </div>
                )}

                {/* Custom URL & Model panel (auto-open for custom, optional toggle for presets) */}
                <div className="mt-2.5">
                  {presetId !== 'custom' && (
                    <button
                      type="button"
                      data-testid="setup-advanced-toggle"
                      aria-expanded={showAdvanced}
                      onClick={() => setShowAdvanced((prev) => !prev)}
                      className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    >
                      {showAdvanced ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
                      <span>
                        {showAdvanced
                          ? t('setupWizard.advancedToggleHide')
                          : t('setupWizard.advancedToggleShow')}
                      </span>
                    </button>
                  )}

                  {(showAdvanced || presetId === 'custom') && (
                    <div
                      data-testid="setup-advanced-panel"
                      className="init-advanced mt-2 space-y-2.5"
                    >
                      <div className="pt-1">
                        <div className="mb-1.5 flex flex-wrap items-baseline justify-between gap-2">
                          <span className="text-[12px] font-semibold text-[var(--text-primary)]">
                            {t('setupWizard.endpointsSectionTitle')}
                          </span>
                          <span className="text-[11px] text-[var(--text-muted)]">
                            {t('setupWizard.endpointsSectionHint')}
                          </span>
                        </div>
                        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                          <div className="flex flex-col gap-1">
                            <label
                              htmlFor="setup-anthropic-url"
                              className="text-[11px] text-[var(--text-secondary)]"
                            >
                              {t('setupWizard.anthropicUrlLabel')}
                            </label>
                            <input
                              ref={urlInputRef}
                              id="setup-anthropic-url"
                              data-testid="setup-anthropic-url"
                              value={anthropicUrl}
                              onChange={(e) => {
                                setAnthropicUrl(e.target.value);
                                if (urlWarning) setUrlWarning(null);
                              }}
                              onBlur={() => setUrlWarning(getCustomUrlWarning(anthropicUrl))}
                              placeholder="https://api.example.com/anthropic"
                              className={inputCls}
                            />
                          </div>
                          <div className="flex flex-col gap-1">
                            <label
                              htmlFor="setup-default-model"
                              className="text-[11px] text-[var(--text-secondary)]"
                            >
                              {t('setupWizard.defaultModelLabel')}
                            </label>
                            <input
                              ref={modelInputRef}
                              id="setup-default-model"
                              data-testid="setup-default-model"
                              value={defaultModel}
                              onChange={(e) => setDefaultModel(e.target.value)}
                              placeholder="deepseek-chat"
                              className={inputCls}
                            />
                          </div>
                        </div>

                        {urlWarning && (
                          <div
                            data-testid="setup-url-warning"
                            className="mt-1.5 text-[11px] text-[var(--accent-warning)]"
                          >
                            {urlWarning === 'missing_protocol'
                              ? t('setupWizard.urlWarnMissingProtocol')
                              : t('setupWizard.urlWarnTrailingMessages')}
                          </div>
                        )}

                        {/* G4: Responses fields shown ONLY when Codex CLI is installed */}
                        {hasCodex && (
                          <div
                            data-testid="setup-codex-responses-fields"
                            className="mt-2 grid grid-cols-1 gap-2.5 sm:grid-cols-2"
                          >
                            <div className="flex flex-col gap-1">
                              <label className="text-[11px] text-[var(--text-secondary)]">
                                {t('setupWizard.responsesUrlLabel')}
                              </label>
                              <input
                                value={responsesUrl}
                                onChange={(e) => setResponsesUrl(e.target.value)}
                                className={inputCls}
                              />
                            </div>
                            <div className="flex flex-col gap-1">
                              <label className="text-[11px] text-[var(--text-secondary)]">
                                {t('setupWizard.responsesModelLabel')}
                              </label>
                              <input
                                value={responsesModel}
                                onChange={(e) => setResponsesModel(e.target.value)}
                                className={inputCls}
                              />
                            </div>
                          </div>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>

          {/* G2 + G5: Structured 6-category connectivity diagnostic card */}
          {diagnostic && !diagnostic.ok && (
            <div
              data-testid="setup-diagnostic-card"
              data-error-code={diagnostic.error_code || ''}
              role="alert"
              className="mb-3 rounded-[6px] border border-[rgba(239,68,68,0.35)] bg-[rgba(239,68,68,0.08)] p-3 text-[12px]"
            >
              <div className="flex items-start gap-2">
                <AlertTriangle size={15} className="mt-0.5 shrink-0 text-[var(--accent-error)]" />
                <div className="min-w-0 flex-1">
                  <div className="font-semibold text-[var(--accent-error)]">
                    {t('setupWizard.diagTitle')}
                  </div>
                  <p className="mt-1 leading-[1.55] text-[var(--text-primary)]">
                    {isZh ? diagnostic.message_zh : diagnostic.message_en}
                  </p>
                  <div className="mt-2.5 flex flex-wrap items-center gap-2">
                    {renderDiagnosticActions(diagnostic)}
                  </div>
                </div>
              </div>
            </div>
          )}

          {error && (
            <div
              data-testid="setup-error-banner"
              role="alert"
              className="mb-3 rounded-[6px] border border-[rgba(239,68,68,0.35)] bg-[rgba(239,68,68,0.1)] px-3 py-2 text-[12px] text-[var(--accent-error)]"
            >
              {error}
            </div>
          )}

          {/* G6: Secondary confirmation panel when skipping on a bare machine */}
          {showSkipConfirm && (
            <div
              data-testid="setup-skip-confirm"
              className="mb-3 rounded-[6px] border border-[rgba(245,158,11,0.35)] bg-[rgba(245,158,11,0.08)] p-3 text-[12px]"
            >
              <div className="font-semibold text-[var(--text-primary)]">
                {t('setupWizard.skipConfirmTitle')}
              </div>
              <p className="mt-1 leading-[1.55] text-[var(--text-secondary)]">
                {t('setupWizard.skipConfirmDesc')}
              </p>
              <div className="mt-2.5 flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  data-testid="setup-skip-cancel-btn"
                  onClick={() => setShowSkipConfirm(false)}
                  className="rounded-[5px] bg-[var(--accent-primary)] px-2.5 py-1 text-[11px] font-medium text-white hover:opacity-90"
                >
                  {t('setupWizard.skipConfirmCancel')}
                </button>
                <button
                  type="button"
                  data-testid="setup-skip-confirm-btn"
                  disabled={submitting}
                  onClick={() => void executeSkip()}
                  className="rounded-[5px] border border-[var(--border-color)] bg-[var(--bg-subtle)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                >
                  {t('setupWizard.skipConfirmProceed')}
                </button>
              </div>
            </div>
          )}

          {/* Footer Action Row */}
          <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
            <div className="text-[12px] text-[var(--text-muted)]">
              {t('setupWizard.footerPrivacyNote')}
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                data-testid="setup-skip-bottom"
                onClick={handleSkipClick}
                disabled={submitting}
                className="rounded-[6px] border border-[var(--border-color)] bg-[var(--bg-subtle)] px-3 py-1.5 text-[12px] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
              >
                {t('setupWizard.skipBottom')}
              </button>
              <button
                type="button"
                data-testid="setup-save-submit"
                onClick={handleSaveAndEnter}
                disabled={submitting}
                className="inline-flex items-center gap-1.5 rounded-[6px] bg-[var(--accent-primary)] px-3.5 py-1.5 text-[12px] font-medium text-white hover:opacity-90 disabled:opacity-60"
              >
                {submitting && <Loader2 size={13} className="animate-spin" />}
                {submitting
                  ? t('setupWizard.testingAndSaving')
                  : mode === 'official' && !isBare
                    ? t('setupWizard.saveLangAndEnter')
                    : t('setupWizard.saveAndEnter')}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
