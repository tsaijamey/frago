/**
 * VirtualPointerOverlay — 虚拟桌面（DesktopPage）与会话配方浮层（SessionRecipeOverlay）共享的
 * 纯网页虚拟鼠标（#vcursor）、点击涟漪（#ripple-layer）与聚光灯/圈选标注层（#overlay-layer）。
 *
 * 严格遵守「共享不复制」原则：零业务逻辑、零独立 WS 订阅，仅承接状态并渲染透明无遮挡指针与高亮标注。
 */

export interface VirtualCursorState {
  visible: boolean;
  x: number;
  y: number;
  clicking?: boolean;
  rippleSeq?: number;
}

export interface SpotlightRectState {
  visible: boolean;
  x: number;
  y: number;
  width: number;
  height: number;
  label?: string;
}

export interface VirtualPointerOverlayProps {
  cursor: VirtualCursorState;
  spotlight?: SpotlightRectState | null;
  testIdPrefix?: string;
}

export default function VirtualPointerOverlay({
  cursor,
  spotlight = null,
  testIdPrefix = 'vp',
}: VirtualPointerOverlayProps) {
  const showSpotlight = Boolean(spotlight && spotlight.visible && spotlight.width > 0 && spotlight.height > 0);
  if (!cursor.visible && !showSpotlight) return null;

  return (
    <div
      className="vp-overlay-root"
      data-testid={`${testIdPrefix}-overlay-root`}
      aria-hidden="true"
    >
      {showSpotlight && spotlight ? (
        <div
          className="vp-spotlight-layer"
          data-testid={`${testIdPrefix}-spotlight-layer`}
        >
          <div
            className="vp-spotlight-box"
            data-testid={`${testIdPrefix}-spotlight-box`}
            style={{
              left: `${spotlight.x}px`,
              top: `${spotlight.y}px`,
              width: `${spotlight.width}px`,
              height: `${spotlight.height}px`,
            }}
          >
            {spotlight.label ? (
              <span
                className="vp-spotlight-label"
                data-testid={`${testIdPrefix}-spotlight-label`}
              >
                {spotlight.label}
              </span>
            ) : null}
          </div>
        </div>
      ) : null}

      {cursor.visible ? (
        <>
          {cursor.rippleSeq ? (
            <span
              key={cursor.rippleSeq}
              className="vp-ripple"
              data-testid={`${testIdPrefix}-ripple`}
              style={{ left: `${cursor.x}px`, top: `${cursor.y}px` }}
            />
          ) : null}
          <div
            className={`vp-vcursor ${cursor.clicking ? 'is-clicking' : ''}`}
            data-testid={`${testIdPrefix}-vcursor`}
            style={{
              transform: `translate3d(${cursor.x}px, ${cursor.y}px, 0)`,
            }}
          >
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
              <path
                d="M4.5 3.5L19.5 11.2L12.6 13.4L10.1 20.5L4.5 3.5Z"
                fill="#111827"
                stroke="#ffffff"
                strokeWidth="1.8"
                strokeLinejoin="round"
              />
            </svg>
          </div>
        </>
      ) : null}
    </div>
  );
}
