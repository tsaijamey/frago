/**
 * OsV2SettingsSpace — Frago OS 2.0 右上角设置空间（100% 零缩水整壳复用）。
 *
 * 直接整壳挂载现行 `SettingsPage`，确保全部 7 大一级分区
 * （capability / general[harnesses|sidecar|profiles] / models / desktop / channels / appearance / about）、
 * 顶栏「初始化配置」向导入口与 `#/settings/<tab>[/<sub>]` 深链 100% 保真。
 */

import SettingsPage from '@/components/settings/SettingsPage';

export interface OsV2SettingsSpaceProps {
  onOpenInitWizard?: () => void;
}

export default function OsV2SettingsSpace({ onOpenInitWizard }: OsV2SettingsSpaceProps) {
  return (
    <div className="v2-container--full" data-testid="v2-settings-space">
      <div className="v2-space-host">
        <SettingsPage onOpenInitWizard={onOpenInitWizard} compactInV2 />
      </div>
    </div>
  );
}
