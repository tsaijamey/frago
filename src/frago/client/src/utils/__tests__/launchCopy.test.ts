/**
 * launchCopy.test.ts — 验证 17 个 SessionLaunchFailureCode 双语文案映射与去重回退
 * （PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1）。
 */

import { beforeAll, describe, expect, it } from 'vitest';
import i18n from '@/i18n';
import {
  SESSION_LAUNCH_FAILURE_CODES,
  SESSION_LAUNCH_HUMAN_ACTION_CODES,
  inferFailedStepStageFromCode,
} from '@/ontology/runtime';
import { resolveLaunchFailureDescription } from '../launchCopy';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

describe('launchCopy · 17 码启动失败诊断双语文案映射与契约护栏', () => {
  it('全部 17 个受控 failure_reason_codes 在中英文下均映射到非空本地化文案，零裸占位符与内部码泄露', async () => {
    expect(SESSION_LAUNCH_FAILURE_CODES).toHaveLength(17);
    expect(SESSION_LAUNCH_HUMAN_ACTION_CODES).toHaveLength(6);

    for (const lang of ['zh', 'en'] as const) {
      await i18n.changeLanguage(lang);
      const t = i18n.t.bind(i18n);
      const fallbackDraftHint = t('osV2.launch.draftPreservedHint');

      for (const code of SESSION_LAUNCH_FAILURE_CODES) {
        const res = resolveLaunchFailureDescription(
          { error: '后端已清洗失败摘要', errorCode: code },
          t
        );
        expect(res.reason).toBe('后端已清洗失败摘要');
        expect(res.hint.length).toBeGreaterThan(8);
        expect(res.hint).not.toContain('osV2.launch.codeHint');
        expect(res.hint).not.toContain('{kernel}');
        expect(res.hint).not.toContain(code);
        if (code !== 'launch_failed') {
          expect(res.hint).not.toBe(fallbackDraftHint);
        }
      }
    }

    await i18n.changeLanguage('zh');
  });

  it('新增 6 码在缺失 error 文本时安全回退 codeHint，文案一致时自动去重显示草稿保全指引', async () => {
    const addedSix = [
      'startup_onboarding_required',
      'startup_modal_blocked',
      'startup_single_writer_locked',
      'startup_quota_or_billing_blocked',
      'startup_process_exited',
      'startup_session_missing',
    ] as const;

    await i18n.changeLanguage('zh');
    const tZh = i18n.t.bind(i18n);
    const zhDraftHint = tZh('osV2.launch.draftPreservedHint');

    for (const code of addedSix) {
      expect(inferFailedStepStageFromCode(code)).toBe('launching');

      const withoutError = resolveLaunchFailureDescription({ error: null, errorCode: code }, tZh);
      const expectedHint = tZh(`osV2.launch.codeHint.${code}`);
      expect(withoutError.reason).toBe(expectedHint);
      expect(withoutError.hint).toBe(zhDraftHint);

      const duplicateError = resolveLaunchFailureDescription(
        { error: expectedHint, errorCode: code },
        tZh
      );
      expect(duplicateError.reason).toBe(expectedHint);
      expect(duplicateError.hint).toBe(zhDraftHint);
    }

    await i18n.changeLanguage('en');
    const tEn = i18n.t.bind(i18n);
    expect(
      resolveLaunchFailureDescription({ error: null, errorCode: 'startup_onboarding_required' }, tEn)
        .reason
    ).toContain('onboarding wizard');
    expect(
      resolveLaunchFailureDescription({ error: null, errorCode: 'startup_single_writer_locked' }, tEn)
        .reason
    ).toContain('another terminal window');
    expect(
      resolveLaunchFailureDescription(
        { error: null, errorCode: 'startup_quota_or_billing_blocked' },
        tEn
      ).reason
    ).toContain('quota');

    await i18n.changeLanguage('zh');
  });
});
