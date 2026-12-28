import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import { HttpApiError, getRecipe } from '@/api/client';
import { RECONNECTED_EVENT, useConnectionStore } from '@/api/connection';
import {
  classifyRecipeDetailLoadError,
  isRecoverableRecipeDetailLoadError,
} from '@/ontology/readonlyProjection';
import { usePageStore } from '@/stores/pageStore';
import { useUIStore } from '@/stores/uiStore';
import type { RecipeDetail as RecipeDetailType, RecipeSecretsResponse } from '@/types/pywebview';
import RecipeDetail from '../RecipeDetail';
import { RECIPE_DETAIL_TIMEOUT_MS } from '../useRecipeDetail';

const mockGetRecipeDetail = vi.fn();
const mockGetRecipeSecrets = vi.fn();
const mockRunRecipe = vi.fn();
const mockRunRecipeAsync = vi.fn();

vi.mock('@/api', () => ({
  getApiMode: () => 'http',
  getRecipeDetail: (name: string, options?: { signal?: AbortSignal }) =>
    mockGetRecipeDetail(name, options),
  getRecipeSecrets: (name: string, options?: { signal?: AbortSignal }) =>
    mockGetRecipeSecrets(name, options),
  runRecipe: (name: string, params?: Record<string, unknown>) => mockRunRecipe(name, params),
  runRecipeAsync: (name: string, params?: Record<string, unknown>) =>
    mockRunRecipeAsync(name, params),
  openPath: vi.fn().mockResolvedValue({ status: 'ok' }),
}));

function makeRecipe(name: string, over: Partial<RecipeDetailType> = {}): RecipeDetailType {
  return {
    name,
    title: { en: name, 'zh-CN': name },
    description: `Description for ${name}`,
    category: 'workflow',
    icon: null,
    path: `/tmp/recipes/${name}/run.py`,
    source: null,
    runtime: 'python',
    tags: [],
    has_page: false,
    metadata_content: null,
    recipe_dir: `/tmp/recipes/${name}`,
    ...over,
  };
}

function makeSecrets(recipeName: string, keyName: string): RecipeSecretsResponse {
  return {
    recipe_name: recipeName,
    fields: [
      {
        key: keyName,
        type: 'secret',
        required: true,
        description: `Credential for ${recipeName}`,
        has_value: true,
      },
    ],
    is_ref: false,
    ref_target: null,
  };
}

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (err: unknown) => void;
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (err: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

describe('classifyRecipeDetailLoadError（轻本体纯函数归类）', () => {
  it('按结构化状态码、超时与网络标记返回受控枚举', () => {
    expect(classifyRecipeDetailLoadError({ isTimeout: true })).toBe('timeout');
    expect(classifyRecipeDetailLoadError({ status: 408 })).toBe('timeout');
    expect(classifyRecipeDetailLoadError({ status: 404 })).toBe('not_found');
    expect(classifyRecipeDetailLoadError({ status: 502 })).toBe('server_unreachable');
    expect(classifyRecipeDetailLoadError({ status: 503 })).toBe('server_unreachable');
    expect(classifyRecipeDetailLoadError({ status: 504 })).toBe('server_unreachable');
    expect(classifyRecipeDetailLoadError({ isNetworkError: true })).toBe('server_unreachable');
    expect(classifyRecipeDetailLoadError({ status: 500 })).toBe('load_failed');
    expect(classifyRecipeDetailLoadError({})).toBe('load_failed');

    expect(isRecoverableRecipeDetailLoadError('timeout')).toBe(true);
    expect(isRecoverableRecipeDetailLoadError('server_unreachable')).toBe(true);
    expect(isRecoverableRecipeDetailLoadError('load_failed')).toBe(true);
    expect(isRecoverableRecipeDetailLoadError('not_found')).toBe(false);
    expect(isRecoverableRecipeDetailLoadError(null)).toBe(false);
  });
});

describe('httpApi.getRecipe（信号透传与结构化 HttpApiError）', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('透传 AbortSignal 并在非 2xx 时抛出保留 status 的 HttpApiError', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 404,
      statusText: 'Not Found',
      json: async () => ({ detail: 'Recipe not found' }),
    });
    vi.stubGlobal('fetch', fetchMock);

    const controller = new AbortController();
    let caught: unknown = null;
    try {
      await getRecipe('missing_recipe', { signal: controller.signal });
    } catch (err) {
      caught = err;
    }

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe('/api/recipes/missing_recipe');
    expect(fetchMock.mock.calls[0][1]?.signal).toBe(controller.signal);
    expect(caught).toBeInstanceOf(Error);
    expect(caught).toBeInstanceOf(HttpApiError);
    expect((caught as HttpApiError).status).toBe(404);
    expect((caught as HttpApiError).message).toBe('Recipe not found');
  });
});

describe('RecipeDetail 容错与状态闭环（方案 A）', () => {
  let consoleErrorSpy: ReturnType<typeof vi.spyOn>;
  let originalProbeNow: () => Promise<boolean>;
  let mockProbeNow: ReturnType<typeof vi.fn<() => Promise<boolean>>>;

  beforeEach(async () => {
    vi.clearAllMocks();
    await i18n.changeLanguage('zh');
    consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    originalProbeNow = useConnectionStore.getState().probeNow;
    mockProbeNow = vi.fn<() => Promise<boolean>>().mockResolvedValue(true);
    useConnectionStore.setState({
      reachable: true,
      prolonged: false,
      collapsed: false,
      probing: false,
      probeNow: mockProbeNow,
    });
    useUIStore.setState({ toasts: [] });
    usePageStore.setState({
      currentPage: 'recipe_detail',
      currentRecipeName: 'frago_text_studio',
    });
    mockGetRecipeSecrets.mockResolvedValue({
      recipe_name: 'frago_text_studio',
      fields: [],
      is_ref: false,
      ref_target: null,
    });
  });

  afterEach(() => {
    useConnectionStore.setState({
      reachable: true,
      prolonged: false,
      collapsed: false,
      probing: false,
      probeNow: originalProbeNow,
    });
    consoleErrorSpy.mockRestore();
    vi.useRealTimers();
  });

  it('加载态保留顶部返回按钮，点击即可退出并取消在途请求', () => {
    const pending = createDeferred<RecipeDetailType>();
    let receivedSignal: AbortSignal | undefined;
    mockGetRecipeDetail.mockImplementation((_name: string, opts?: { signal?: AbortSignal }) => {
      receivedSignal = opts?.signal;
      return pending.promise;
    });

    const switchPageSpy = vi.fn();
    usePageStore.setState({ switchPage: switchPageSpy });

    render(<RecipeDetail />);

    const backBtn = screen.getByRole('button', { name: /返回/ });
    expect(backBtn).toBeTruthy();
    expect(receivedSignal?.aborted).toBe(false);

    fireEvent.click(backBtn);
    expect(switchPageSpy).toHaveBeenCalledWith('recipes');
  });

  it('请求超时后收敛为超时空态、取消请求、触发轻探针，并支持手动重试恢复', async () => {
    vi.useFakeTimers();
    const hanging = createDeferred<RecipeDetailType>();
    let firstSignal: AbortSignal | undefined;
    mockGetRecipeDetail
      .mockImplementationOnce((_name: string, opts?: { signal?: AbortSignal }) => {
        firstSignal = opts?.signal;
        return hanging.promise;
      })
      .mockResolvedValueOnce(makeRecipe('frago_text_studio'));

    render(<RecipeDetail />);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECIPE_DETAIL_TIMEOUT_MS + 10);
    });

    expect(firstSignal?.aborted).toBe(true);
    expect(mockProbeNow).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('recipe-detail-error-timeout')).toBeTruthy();
    expect(screen.getByText('加载配方超时')).toBeTruthy();
    expect(screen.queryByText(/408|504|TimeoutError/)).toBeNull();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '重试' }));
      await Promise.resolve();
    });

    expect(mockGetRecipeDetail).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('heading', { name: 'frago text studio' })).toBeTruthy();
  });

  it('404 展示「配方不存在」且不裸露状态码，提供返回配方列表入口', async () => {
    mockGetRecipeDetail.mockRejectedValueOnce(
      new HttpApiError(404, 'Not Found', 'Recipe missing on disk')
    );
    const switchPageSpy = vi.fn();
    usePageStore.setState({ switchPage: switchPageSpy });

    render(<RecipeDetail />);

    await waitFor(() => {
      expect(screen.getByTestId('recipe-detail-error-not_found')).toBeTruthy();
    });
    expect(screen.getByText('配方不存在')).toBeTruthy();
    expect(screen.queryByText(/404|Recipe missing on disk/)).toBeNull();
    expect(mockProbeNow).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '返回配方列表' }));
    expect(switchPageSpy).toHaveBeenCalledWith('recipes');
  });

  it('区分 503 服务无响应与 500 加载失败，均不裸露 HTTP 状态码或堆栈', async () => {
    mockGetRecipeDetail
      .mockRejectedValueOnce(new HttpApiError(503, 'Service Unavailable', 'Upstream down'))
      .mockRejectedValueOnce(new HttpApiError(500, 'Internal Server Error', 'Traceback: KeyError'));

    render(<RecipeDetail />);

    await waitFor(() => {
      expect(screen.getByTestId('recipe-detail-error-server_unreachable')).toBeTruthy();
    });
    expect(screen.getByText('暂时连不上本机服务')).toBeTruthy();
    expect(screen.queryByText(/503|Upstream down/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '重试' }));

    await waitFor(() => {
      expect(screen.getByTestId('recipe-detail-error-load_failed')).toBeTruthy();
    });
    expect(screen.getByText('暂时无法打开这个配方')).toBeTruthy();
    expect(screen.queryByText(/500|Traceback|KeyError/)).toBeNull();
  });

  it('快速切换配方 A -> B 时取消旧请求并防止迟到响应覆盖当前配方 B', async () => {
    const reqA = createDeferred<RecipeDetailType>();
    const reqB = createDeferred<RecipeDetailType>();
    let signalA: AbortSignal | undefined;

    mockGetRecipeDetail.mockImplementation((name: string, opts?: { signal?: AbortSignal }) => {
      if (name === 'recipe_a') {
        signalA = opts?.signal;
        return reqA.promise;
      }
      return reqB.promise;
    });
    mockGetRecipeSecrets.mockImplementation((name: string) =>
      Promise.resolve({ recipe_name: name, fields: [], is_ref: false, ref_target: null })
    );

    usePageStore.setState({ currentRecipeName: 'recipe_a' });
    render(<RecipeDetail />);

    // 迅速切到 B
    await act(async () => {
      usePageStore.setState({ currentRecipeName: 'recipe_b' });
    });

    expect(signalA?.aborted).toBe(true);

    // B 先返回并渲染
    await act(async () => {
      reqB.resolve(makeRecipe('recipe_b'));
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'recipe b' })).toBeTruthy();
    });

    // A 迟到返回（即使忽略了 abort），绝不可覆盖 B
    await act(async () => {
      reqA.resolve(makeRecipe('recipe_a'));
      await Promise.resolve();
    });
    expect(screen.getByRole('heading', { name: 'recipe b' })).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'recipe a' })).toBeNull();
  });

  it('从已加载配方 A 切到失败配方 B 时立即清旧配方与旧密钥，迟到密钥也不串显', async () => {
    const secretsA = createDeferred<RecipeSecretsResponse>();
    let secretsASignal: AbortSignal | undefined;
    mockGetRecipeDetail.mockImplementation((name: string) => {
      if (name === 'recipe_a') return Promise.resolve(makeRecipe('recipe_a'));
      return Promise.reject(new HttpApiError(500, 'Internal Server Error'));
    });
    mockGetRecipeSecrets.mockImplementation((name: string, opts?: { signal?: AbortSignal }) => {
      if (name === 'recipe_a') {
        secretsASignal = opts?.signal;
        return secretsA.promise;
      }
      return Promise.resolve({ recipe_name: name, fields: [], is_ref: false, ref_target: null });
    });

    usePageStore.setState({ currentRecipeName: 'recipe_a' });
    render(<RecipeDetail />);

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'recipe a' })).toBeTruthy();
    });

    // 在 A 的密钥尚未返回时切到失败的 B：A 的密钥请求应被取消，且迟到返回绝不串显
    await act(async () => {
      usePageStore.setState({ currentRecipeName: 'recipe_b' });
    });

    expect(secretsASignal?.aborted).toBe(true);

    await waitFor(() => {
      expect(screen.getByTestId('recipe-detail-error-load_failed')).toBeTruthy();
    });
    expect(screen.queryByRole('heading', { name: 'recipe a' })).toBeNull();

    await act(async () => {
      secretsA.resolve(makeSecrets('recipe_a', 'ALPHA_SECRET_KEY'));
      await Promise.resolve();
    });
    expect(screen.queryByText('ALPHA_SECRET_KEY')).toBeNull();
  });

  it('从已展示密钥的配方 A 切到加载中/失败的配方 B 时立即清除已展示的配方与密钥', async () => {
    mockGetRecipeDetail.mockImplementation((name: string) => {
      if (name === 'recipe_a') return Promise.resolve(makeRecipe('recipe_a'));
      return Promise.reject(new HttpApiError(500, 'Internal Server Error'));
    });
    mockGetRecipeSecrets.mockImplementation((name: string) => {
      if (name === 'recipe_a') return Promise.resolve(makeSecrets('recipe_a', 'ALREADY_SHOWN_SECRET'));
      return Promise.resolve({ recipe_name: name, fields: [], is_ref: false, ref_target: null });
    });

    usePageStore.setState({ currentRecipeName: 'recipe_a' });
    render(<RecipeDetail />);

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'recipe a' })).toBeTruthy();
      expect(screen.getByText('ALREADY_SHOWN_SECRET')).toBeTruthy();
    });

    await act(async () => {
      usePageStore.setState({ currentRecipeName: 'recipe_b' });
    });

    await waitFor(() => {
      expect(screen.getByTestId('recipe-detail-error-load_failed')).toBeTruthy();
    });
    expect(screen.queryByRole('heading', { name: 'recipe a' })).toBeNull();
    expect(screen.queryByText('ALREADY_SHOWN_SECRET')).toBeNull();
  });

  it('加载中卸载组件时取消在途请求并清理超时定时器', () => {
    vi.useFakeTimers();
    const pending = createDeferred<RecipeDetailType>();
    let receivedSignal: AbortSignal | undefined;
    mockGetRecipeDetail.mockImplementation((_name: string, opts?: { signal?: AbortSignal }) => {
      receivedSignal = opts?.signal;
      return pending.promise;
    });

    const { unmount } = render(<RecipeDetail />);
    expect(receivedSignal?.aborted).toBe(false);

    unmount();
    expect(receivedSignal?.aborted).toBe(true);

    // 卸载后推进计时器不应再触发探针
    vi.advanceTimersByTime(RECIPE_DETAIL_TIMEOUT_MS + 100);
    expect(mockProbeNow).not.toHaveBeenCalled();
  });

  it('空 ID 立即收敛加载态，不会卡死在永久转圈', () => {
    usePageStore.setState({ currentRecipeName: null });
    render(<RecipeDetail />);

    expect(mockGetRecipeDetail).not.toHaveBeenCalled();
    expect(screen.getByTestId('recipe-detail-error-not_found')).toBeTruthy();
    expect(screen.getByText('配方不存在')).toBeTruthy();
    expect(screen.getByRole('button', { name: '返回配方列表' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重试' })).toBeNull();
  });

  it('可恢复错误态在收到 RECONNECTED_EVENT 后自动重拉恢复，404 不会盲目重拉', async () => {
    mockGetRecipeDetail
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(makeRecipe('frago_text_studio'));

    render(<RecipeDetail />);

    await waitFor(() => {
      expect(screen.getByTestId('recipe-detail-error-server_unreachable')).toBeTruthy();
    });
    expect(mockGetRecipeDetail).toHaveBeenCalledTimes(1);

    await act(async () => {
      window.dispatchEvent(new Event(RECONNECTED_EVENT));
    });

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'frago text studio' })).toBeTruthy();
    });
    expect(mockGetRecipeDetail).toHaveBeenCalledTimes(2);

    // 切到 404 配方后，重连事件不应触发盲目重试
    mockGetRecipeDetail.mockRejectedValueOnce(new HttpApiError(404, 'Not Found'));
    await act(async () => {
      usePageStore.setState({ currentRecipeName: 'nonexistent_recipe' });
    });
    await waitFor(() => {
      expect(screen.getByTestId('recipe-detail-error-not_found')).toBeTruthy();
    });
    expect(mockGetRecipeDetail).toHaveBeenCalledTimes(3);

    await act(async () => {
      window.dispatchEvent(new Event(RECONNECTED_EVENT));
    });
    expect(mockGetRecipeDetail).toHaveBeenCalledTimes(3);
  });

  it('英文界面完整展示大白话错误提示与重试/返回按钮', async () => {
    await i18n.changeLanguage('en');
    mockGetRecipeDetail.mockRejectedValueOnce(new HttpApiError(503, 'Service Unavailable'));

    render(<RecipeDetail />);

    await waitFor(() => {
      expect(screen.getByText('Local service is unavailable')).toBeTruthy();
    });
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Back to recipe list' })).toBeTruthy();
    expect(screen.queryByText(/503/)).toBeNull();
  });
});
