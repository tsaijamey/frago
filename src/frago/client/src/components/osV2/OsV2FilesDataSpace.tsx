/**
 * OsV2FilesDataSpace — Dock 3 文件和数据空间。
 *
 * 顶部轻分段切换「文件浏览」（真实 `FileBrowserPage` + 已钉选文件芯片）与
 * 「数据仓库备份」（真实 `DataRepoPage`），两视图保活不丢当前目录与同步态。
 */

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Database, File as FileIcon, Folder, FolderTree } from 'lucide-react';
import { filePinLabel, useFilePins } from '@/stores/filePins';
import FileBrowserPage from '@/components/fileBrowser/FileBrowserPage';
import DataRepoPage from '@/components/dataRepo/DataRepoPage';
import type { OsV2FilesTab } from './OsV2SwitchMap';

export interface OsV2FilesDataSpaceProps {
  activeTab: OsV2FilesTab;
  onChangeTab: (tab: OsV2FilesTab) => void;
}

export default function OsV2FilesDataSpace({
  activeTab,
  onChangeTab,
}: OsV2FilesDataSpaceProps) {
  const { t } = useTranslation();
  const pins = useFilePins((s) => s.pins);
  const activePath = useFilePins((s) => s.activePath);
  const openPin = useFilePins((s) => s.openPin);

  const [mountedTabs, setMountedTabs] = useState<OsV2FilesTab[]>([activeTab]);

  useEffect(() => {
    setMountedTabs((prev) => (prev.includes(activeTab) ? prev : [...prev, activeTab]));
  }, [activeTab]);

  return (
    <div className="v2-container--full" data-testid="v2-files-data-space">
      <div className="v2-space-bar">
        <div className="v2-segmented" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'files'}
            className={`v2-seg-btn ${activeTab === 'files' ? 'active' : ''}`}
            data-testid="v2-files-tab-files"
            onClick={() => onChangeTab('files')}
          >
            <FolderTree size={14} strokeWidth={1.6} />
            <span>{t('osV2.spaces.filesBrowser')}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'data_repo'}
            className={`v2-seg-btn ${activeTab === 'data_repo' ? 'active' : ''}`}
            data-testid="v2-files-tab-data-repo"
            onClick={() => onChangeTab('data_repo')}
          >
            <Database size={14} strokeWidth={1.6} />
            <span>{t('osV2.spaces.dataRepo')}</span>
          </button>
        </div>

        {activeTab === 'files' && pins.length > 0 ? (
          <div className="v2-pin-strip" data-testid="v2-file-pins">
            {pins.map((pin) => {
              const label = filePinLabel(pin.path);
              const isCurrent = activePath === pin.path;
              return (
                <button
                  key={pin.path}
                  type="button"
                  className={`v2-pin-chip ${isCurrent ? 'active' : ''}`}
                  title={pin.path}
                  onClick={() => openPin(pin)}
                >
                  {pin.is_dir ? (
                    <Folder size={13} strokeWidth={1.6} />
                  ) : (
                    <FileIcon size={13} strokeWidth={1.6} />
                  )}
                  <span>{label}</span>
                </button>
              );
            })}
          </div>
        ) : null}
      </div>

      <div className="v2-space-host">
        {mountedTabs.includes('files') ? (
          <div
            style={{
              display: activeTab === 'files' ? 'flex' : 'none',
              flex: 1,
              minHeight: 0,
              flexDirection: 'column',
              overflow: 'hidden',
            }}
          >
            <FileBrowserPage compactInV2 />
          </div>
        ) : null}
        {mountedTabs.includes('data_repo') ? (
          <div
            style={{
              display: activeTab === 'data_repo' ? 'flex' : 'none',
              flex: 1,
              minHeight: 0,
              flexDirection: 'column',
              overflow: 'hidden',
            }}
          >
            <DataRepoPage compactInV2 />
          </div>
        ) : null}
      </div>
    </div>
  );
}
