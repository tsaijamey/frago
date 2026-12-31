"""Extension-backed ChromeBackend.

Sends JSON-RPC commands over the native messaging daemon's unix socket.
The daemon must already be running (``frago extension daemon``) and the
browser must have the frago bridge extension loaded and connected.
"""
from __future__ import annotations

import base64
import platform as _platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, NamedTuple

from ..extension.native_host import SOCK_PATH, DaemonClient
from ..profile_seed import system_profile_dir
from .base import (
    MAX_TABS_PER_GROUP,
    ChromeBackend,
    ClickResult,
    ContentResult,
    ExecResult,
    NavigateResult,
    ScreenshotResult,
)


class ExtensionBackendError(RuntimeError):
    """An error the bridge answered with — the bridge itself is fine.

    ``code`` is the numeric JSON-RPC code; group errors also carry a
    named code in ``data["code"]`` (``GROUP_TAB_LIMIT`` and friends),
    which is the one the books document and the CLI reports.
    """

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


class ExtensionChromeBackend(ChromeBackend):
    name = "extension"

    def __init__(self, *, sock_path: Path | None = None,
                 timeout: float = 30.0) -> None:
        self.sock_path = sock_path or SOCK_PATH
        self.timeout = timeout
        self._client: DaemonClient | None = None

    def _rpc(self, method: str, params: dict, *, _allow_wake_retry: bool = True) -> Any:
        try:
            client = DaemonClient(self.sock_path)
            try:
                resp = client.call(method, params, timeout=self.timeout)
            finally:
                client.close()
        except (FileNotFoundError, ConnectionError, OSError):
            if _allow_wake_retry and self._try_wake_slept_cft(method):
                return self._rpc(method, params, _allow_wake_retry=False)
            raise
        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            err_code = err.get("code", -32000)
            # If managed CfT was put to sleep by host resource boundary, smoothly relaunch on demand.
            if (
                _allow_wake_retry
                and err_code == -32002
                and self._try_wake_slept_cft(method)
            ):
                return self._rpc(method, params, _allow_wake_retry=False)
            raise ExtensionBackendError(err_code,
                                        err.get("message", ""),
                                        err.get("data"))
        return resp.get("result")

    def _try_wake_slept_cft(self, method: str) -> bool:
        """Auto-relaunch Frago-managed CfT if it was recently slept by resource-boundary guard."""
        if method in ("system.info", "system.activity"):
            return False
        try:
            from frago.resource_boundary.browser_sleep import (
                ensure_managed_cft_awake,
                was_managed_cft_recently_slept,
            )

            if not was_managed_cft_recently_slept():
                return False
            res = ensure_managed_cft_awake(bridge_timeout=min(30.0, max(5.0, self.timeout)))
            return bool(res.get("woken"))
        except Exception:
            return False

    # --- ChromeBackend -------------------------------------------------

    def start(self) -> dict:
        """Ping the bridge. Does NOT launch Chrome (that's a CLI concern).

        MVP P1 decision: browser launching is done separately — the
        extension cannot start Chrome itself. Callers should either
        (a) launch Chrome manually with ``--load-extension=<bundle>`` or
        (b) use ``frago extension launch`` (see CLI).
        """
        info = self._rpc("system.info", {})
        return {"backend": "extension", "bridge": info}

    def navigate(self, url: str, group: str, *,
                 timeout: float = 15.0,
                 new: bool = False) -> NavigateResult:
        """Open ``url`` in the group — reusing its current tab, or in a
        new tab of the same group when ``new`` is set.

        The reused tab is the group's *current* one (last navigated or
        switched to), never the browser's active tab: a person may be
        looking at their own page while the agent works.
        """
        r = self._rpc("tab.navigate",
                      {"url": url, "group": group, "new": bool(new),
                       "timeout": int(timeout * 1000)})
        return NavigateResult(tab_id=r["tab_id"], url=r["url"],
                              title=r["title"], group=r.get("group", group),
                              opened_new=bool(r.get("opened_new")),
                              tabs_in_group=r.get("tabs_in_group"),
                              tab_limit=r.get("tab_limit",
                                              MAX_TABS_PER_GROUP))

    def exec_js(self, script: str, group: str) -> ExecResult:
        r = self._rpc("dom.exec_js", {"script": script, "group": group})
        return ExecResult(value=r.get("value"))

    def get_content(self, group: str, *,
                    selector: str | None = None) -> ContentResult:
        r = self._rpc("dom.get_content",
                      {"group": group, "selector": selector})
        return ContentResult(
            text=r.get("text", ""), html=r.get("html", ""),
            title=r.get("title", ""), url=r.get("url", ""),
        )

    def click(self, selector: str, group: str) -> ClickResult:
        r = self._rpc("dom.click", {"selector": selector, "group": group})
        return ClickResult(success=bool(r.get("success")))

    def screenshot(self, group: str, *,
                   output: str | None = None) -> ScreenshotResult:
        r = self._rpc("visual.screenshot", {"group": group, "output": output})
        b64 = r.get("png_base64")
        path = None
        if output and b64:
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            Path(output).write_bytes(base64.b64decode(b64))
            path = output
        return ScreenshotResult(path=path, png_base64=b64,
                                tab_id=r.get("tab_id"))

    # ─── Batch 1: tab management ─────────────────────────────────────

    def stop(self) -> dict:
        """Extension backend does not manage Chrome lifecycle.

        The daemon and extension stay up regardless; ``stop`` is
        documented as a CDP-only concept. Return a diagnostic dict so
        callers can detect the no-op explicitly.
        """
        return {"backend": "extension", "stopped": False,
                "note": "extension backend does not own Chrome process; "
                        "close Chrome manually or use `frago extension "
                        "daemon stop` to stop the bridge"}

    def status(self) -> dict:
        info = self._rpc("system.info", {})
        return {"backend": "extension", "ok": True, "bridge": info}

    def list_tabs(self, group: str) -> dict:
        return self._rpc("tabs.list", {"group": group})

    def switch_tab(self, group: str, tab_id: str, *,
                   activate: bool = False) -> dict:
        return self._rpc("tabs.switch",
                         {"group": group, "tab_id": _coerce_tab_id(tab_id),
                          "activate": bool(activate)})

    def close_tab(self, group: str, tab_id: str) -> dict:
        return self._rpc("tabs.close",
                         {"group": group, "tab_id": _coerce_tab_id(tab_id)})

    def list_groups(self) -> dict:
        r = self._rpc("groups.list", {})
        return r.get("groups", {})

    def group_info(self, name: str) -> dict:
        return self._rpc("groups.info", {"name": name})

    def group_close(self, name: str) -> dict:
        return self._rpc("groups.close", {"name": name})

    def group_cleanup(self) -> dict:
        return self._rpc("groups.cleanup", {})

    def reset(self, group: str | None = None) -> dict:
        return self._rpc("tabs.reset", {"group": group})

    def scroll(self, distance: int, group: str, *,
               activate: bool = False) -> dict:
        """Scroll and report the *actual* movement.

        Returns ``requested`` / ``scrolled`` / ``y`` / ``max_y`` /
        ``at_bottom`` / ``hidden`` / ``activated``, plus a ``hint`` when
        the page could not move. ``scrolled`` is the measured delta, so
        "page could not move" is distinguishable from "page moved N px"
        — the old contract echoed the request and made both identical.

        Nothing about the browser's visible state changes by default:
        the agent works in the background while a person may be looking
        at that very window. Visibility-gated sites (x.com's timeline)
        render nothing while their tab is not the active tab of its
        window; that shows up as ``scrolled: 0`` with ``hidden: true``
        and a hint, not as a silent success. Pass ``activate`` to allow
        bringing the tab to front inside its own window (no window or
        app focus steal) and retrying once — ``activated`` says whether
        it happened.
        """
        params: dict = {"distance": int(distance), "group": group}
        if activate:
            params["activate"] = True
        return self._rpc("page.scroll", params)

    def scroll_to(self, group: str, *, selector: str | None = None,
                  text: str | None = None, block: str = "center",
                  activate: bool = False) -> dict:
        if not selector and not text:
            raise ValueError("scroll_to: selector or text required")
        params: dict = {"group": group, "selector": selector,
                        "text": text, "block": block}
        if activate:
            params["activate"] = True
        return self._rpc("page.scroll_to", params)

    def zoom(self, factor: float, group: str) -> dict:
        return self._rpc("page.zoom",
                         {"factor": float(factor), "group": group})

    def get_title(self, group: str) -> str:
        r = self._rpc("page.get_title", {"group": group})
        return r.get("title", "") if isinstance(r, dict) else str(r)

    # ─── Visual effects (P3.1 / I) ─────────────────────────────────

    def highlight(self, selector: str, group: str, *,
                  color: str = "magenta", border_width: int = 3,
                  lifetime: int = 0) -> dict:
        return self._rpc("visual.highlight", {
            "selector": selector, "group": group, "color": color,
            "border_width": border_width, "lifetime": lifetime})

    def pointer(self, selector: str, group: str, *,
                lifetime: int = 0) -> dict:
        return self._rpc("visual.pointer", {
            "selector": selector, "group": group, "lifetime": lifetime})

    def spotlight(self, selector: str, group: str, *,
                  lifetime: int = 0) -> dict:
        return self._rpc("visual.spotlight", {
            "selector": selector, "group": group, "lifetime": lifetime})

    def annotate(self, selector: str, text: str, group: str, *,
                 position: str = "top", lifetime: int = 0) -> dict:
        return self._rpc("visual.annotate", {
            "selector": selector, "text": text, "group": group,
            "position": position, "lifetime": lifetime})

    def underline(self, selector: str, group: str, *,
                  color: str = "magenta", width: int = 3,
                  duration: int = 1000) -> dict:
        return self._rpc("visual.underline", {
            "selector": selector, "group": group, "color": color,
            "width": width, "duration": duration})

    def clear_effects(self, group: str) -> dict:
        return self._rpc("visual.clear_effects", {"group": group})

    # ── capture：debugger screencast / CDP 透传 / tabCapture 录制 ──
    #
    # 这些能力让"取某个 tab 的画面流"和"把某个 tab 录成视频文件"
    # 都发生在扩展驱动的浏览器里——不再需要单独拉起 CDP 实例。

    def capture_cdp(self, method: str, params: dict | None = None, *,
                    group: str | None = None, tab_id: int | None = None) -> Any:
        p: dict[str, Any] = {"method": method, "params": params or {}}
        if group:
            p["group"] = group
        if tab_id:
            p["tab_id"] = tab_id
        return self._rpc("capture.cdp", p)

    def screencast_start(self, *, group: str | None = None,
                         tab_id: int | None = None, quality: int = 80,
                         max_width: int = 1920, max_height: int = 1080) -> dict:
        p: dict[str, Any] = {"quality": quality, "max_width": max_width,
                             "max_height": max_height}
        if group:
            p["group"] = group
        if tab_id:
            p["tab_id"] = tab_id
        return self._rpc("capture.screencast_start", p)

    def screencast_stop(self, *, group: str | None = None,
                        tab_id: int | None = None) -> dict:
        p: dict[str, Any] = {}
        if group:
            p["group"] = group
        if tab_id:
            p["tab_id"] = tab_id
        return self._rpc("capture.screencast_stop", p)

    def record_tab(self, output: Path, *, group: str | None = None,
                   tab_id: int | None = None, duration: float = 10.0,
                   fps: int = 30, timeout: float = 30.0) -> dict:
        """把一个 tab 录成 mp4（debugger screencast 帧流 + ffmpeg 编码）。

        为什么不用 tabCapture：`getMediaStreamId` 受 activeTab 手势门槛
        约束（用户必须点过扩展图标），agent 程序化调用会被
        "Extension has not been invoked" 拦下。debugger screencast 只要
        manifest 有 debugger 权限即可，零手势。

        双通道：一条裸连接只做监听（daemon 把扩展的无 id 通知广播给
        所有客户端），指令走独立的 DaemonClient。帧按真实到达时刻编码，
        静止页面不重绘不发帧，节奏靠时间戳还原。
        """
        import asyncio
        import shutil as _shutil
        import subprocess as _sp
        import tempfile
        import time as _time

        if not _shutil.which("ffmpeg"):
            raise ExtensionBackendError(-1, "本机没有 ffmpeg")

        async def _run() -> dict:
            from ..extension import native_host as nh
            from ..extension.transport import open_bridge_connection

            reader, writer = await open_bridge_connection(
                self.sock_path, role="client")

            frames_dir = Path(tempfile.mkdtemp(prefix="frago-rec-"))
            stamps: list[float] = []
            target_tab: dict[str, Any] = {}

            async def listen() -> None:
                t0 = _time.time()
                idx = 0
                while True:
                    msg = await nh.read_frame_async(reader)
                    if msg is None:
                        break
                    if msg.get("method") != "capture.frame":
                        continue
                    p = msg.get("params") or {}
                    if target_tab and p.get("tab_id") != target_tab.get("id"):
                        continue
                    (frames_dir / f"f{idx:06d}.jpg").write_bytes(
                        base64.b64decode(p["data"]))
                    stamps.append(_time.time() - t0)
                    idx += 1

            task = asyncio.create_task(listen())
            client = DaemonClient(self.sock_path)
            sel: dict[str, Any] = {}
            if group:
                sel["group"] = group
            if tab_id:
                sel["tab_id"] = tab_id
            try:
                resp = await client.call_async(
                    "capture.screencast_start", sel, timeout)
                if resp.get("error"):
                    raise ExtensionBackendError(
                        resp["error"].get("code", -1),
                        resp["error"].get("message", "screencast_start failed"))
                target_tab["id"] = resp["result"]["tab_id"]
                await asyncio.sleep(duration)
                await client.call_async("capture.screencast_stop", sel, timeout)
                await asyncio.sleep(0.3)  # 收尾：在途帧落地
            finally:
                task.cancel()
                await client.close_async()
                writer.close()

            if not stamps:
                _shutil.rmtree(frames_dir, ignore_errors=True)
                raise ExtensionBackendError(
                    -1, "没有收到任何帧——页面全程静止或 screencast 未生效")

            # 按帧的真实到达时刻编码（concat demuxer 逐帧写时长）
            lines = []
            for i, ts in enumerate(stamps):
                # 尾帧撑到录制结束时刻：静态页面最后一帧之后不再重绘，
                # 不撑的话 6 秒录制会缩成零点几秒。
                nxt = (stamps[i + 1] if i + 1 < len(stamps)
                       else max(ts + 1 / fps, duration))
                lines.append(f"file '{frames_dir / f'f{i:06d}.jpg'}'")
                lines.append(f"duration {max(nxt - ts, 1 / 120):.5f}")
            lines.append(f"file '{frames_dir / f'f{len(stamps) - 1:06d}.jpg'}'")
            listing = frames_dir / "frames.txt"
            listing.write_text("\n".join(lines))
            output.parent.mkdir(parents=True, exist_ok=True)
            proc = _sp.run(
                ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                 "-i", str(listing), "-fps_mode", "cfr", "-r", str(fps),
                 "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                 "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                 "-pix_fmt", "yuv420p", str(output)],
                capture_output=True, text=True)
            _shutil.rmtree(frames_dir, ignore_errors=True)
            if proc.returncode != 0:
                raise ExtensionBackendError(
                    -1, f"ffmpeg 失败: {proc.stderr[-800:]}")
            return {"output": str(output), "frames": len(stamps),
                    "duration_sec": round(stamps[-1], 2),
                    "bytes": output.stat().st_size}

        return asyncio.run(_run())

    def detect_anti_bot(self, group: str) -> dict:
        """Probe the current page for anti-bot challenge presence.

        Returns a dict with at minimum ``{"challenge": bool, "title": str,
        "url": str}``. When ``challenge`` is True, additional keys:

        - ``type``: ``"interactive"`` | ``"invisible_or_static"`` | ``"blocked"``
        - ``needs_human``: True only for ``interactive`` (CAPTCHA widgets
          require trusted user gestures — agents must NOT click).
        - ``detector``: which heuristic fired (``selector``, ``title``,
          ``cf-ray``, ``body-captcha-text``, ``body-blocked-text``).

        Recipe layer's recommended response:

        - ``challenge=False`` → proceed
        - ``type=interactive`` → pause + notify human, do **not** auto-click
        - ``type=invisible_or_static`` → wait 5-15s and re-probe (JS
          challenges typically self-resolve)
        - ``type=blocked`` → fail loud; the call needs different IP /
          cooldown / different account, not retry

        Detection is heuristic and lossy — extension-only (no CDP analog).
        """
        return self._rpc("detect.anti_bot", {"group": group})

    def send_command(self, method: str, params: dict) -> Any:
        return self._rpc(method, params)


def _coerce_tab_id(tab_id: Any) -> Any:
    """Extension uses integer Chrome tab IDs; CDP uses hex strings.

    If the caller passes a numeric-looking string, coerce; otherwise
    pass through so the RPC returns a clear error.
    """
    if isinstance(tab_id, int):
        return tab_id
    if isinstance(tab_id, str) and tab_id.isdigit():
        return int(tab_id)
    return tab_id


# ═════════════════════════ Browser detection ═════════════════════════
#
# Extension mode requires a Chromium-class browser whose stable channel
# still honors ``--load-extension``. Chrome Stable is **intentionally
# excluded**: since v137 it silently refuses --load-extension on user
# profiles (anti-sideload hardening, same family as Chrome 127's
# --remote-debugging-port block on default profiles).
#
# Priority within OS reflects "most likely already installed" + "least
# friction to ask user to install" trade-off:
#   Edge Stable > Chromium > Chrome Beta/Dev/Canary > Brave > Vivaldi


class BrowserChoice(NamedTuple):
    path: str   # absolute binary path
    brand: str  # "cft" | "edge" | "edge-beta" | "edge-dev" | "chromium"
                # | "chrome-beta" | "chrome-dev" | "chrome-canary"
                # | "brave" | "vivaldi"


# ── Chrome for Testing (frago's own) ────────────────────────────────
#
# Every browser below this block is one the *user* installed, so frago
# looks for it where that vendor's installer puts it — hence the literal
# absolute paths. Chrome for Testing is the opposite: frago downloads it
# itself, so frago decides where it lives, and that location must be the
# same on every machine. It is therefore derived from the frago home
# directory and never hardcoded.
#
# Google publishes one archive per platform/arch and each unpacks to its
# own top-level directory, so the path *below* the root unavoidably
# differs per platform. The root is the cross-platform invariant.

CFT_DIR_NAME = "chrome-for-testing"

_CFT_RELATIVE_BINARIES: dict[str, tuple[str, ...]] = {
    "Darwin": (
        "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/"
        "Google Chrome for Testing",
        "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/"
        "Google Chrome for Testing",
    ),
    "Linux": (
        "chrome-linux64/chrome",
        "chrome-linux-arm64/chrome",
    ),
    "Windows": (
        r"chrome-win64\chrome.exe",
        r"chrome-win32\chrome.exe",
    ),
}


def cft_root() -> Path:
    """Where frago keeps its own Chrome for Testing download.

    Identical on every user's machine: ``~/.frago/tools/chrome-for-testing``.
    ``~/.frago/tools`` is already the home for large third-party payloads
    frago fetches rather than ships, and is git-ignored there.
    """
    return Path.home() / ".frago" / "tools" / CFT_DIR_NAME


def cft_binary() -> Path | None:
    """Resolve the Chrome for Testing executable, or None if not fetched."""
    root = cft_root()
    if not root.exists():
        return None
    for rel in _CFT_RELATIVE_BINARIES.get(_platform.system(), ()):
        candidate = root / rel
        if candidate.exists():
            return candidate
    return None


_BROWSER_CANDIDATES_LINUX: list[tuple[str, str]] = [
    ("/usr/bin/microsoft-edge",            "edge"),
    ("/usr/bin/microsoft-edge-stable",     "edge"),
    ("/usr/bin/microsoft-edge-beta",       "edge-beta"),
    ("/usr/bin/microsoft-edge-dev",        "edge-dev"),
    ("/usr/bin/chromium",                  "chromium"),
    ("/usr/bin/chromium-browser",          "chromium"),
    ("/snap/bin/chromium",                 "chromium"),
    ("/usr/bin/google-chrome-beta",        "chrome-beta"),
    ("/usr/bin/google-chrome-dev",         "chrome-dev"),
    ("/usr/bin/google-chrome-unstable",    "chrome-canary"),
    ("/usr/bin/brave-browser",             "brave"),
    ("/usr/bin/brave-browser-stable",      "brave"),
    ("/usr/bin/vivaldi",                   "vivaldi"),
    ("/usr/bin/vivaldi-stable",            "vivaldi"),
]

_BROWSER_CANDIDATES_MACOS: list[tuple[str, str]] = [
    ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",          "edge"),
    ("/Applications/Microsoft Edge Beta.app/Contents/MacOS/Microsoft Edge Beta", "edge-beta"),
    ("/Applications/Microsoft Edge Dev.app/Contents/MacOS/Microsoft Edge Dev",  "edge-dev"),
    ("/Applications/Chromium.app/Contents/MacOS/Chromium",                       "chromium"),
    ("/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",   "chrome-beta"),
    ("/Applications/Google Chrome Dev.app/Contents/MacOS/Google Chrome Dev",     "chrome-dev"),
    ("/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary", "chrome-canary"),
    ("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",             "brave"),
    ("/Applications/Vivaldi.app/Contents/MacOS/Vivaldi",                          "vivaldi"),
]

_BROWSER_CANDIDATES_WINDOWS: list[tuple[str, str]] = [
    # Edge — comes pre-installed on modern Windows, both Program Files variants
    (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",       "edge"),
    (r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",             "edge"),
    (r"C:\Program Files (x86)\Microsoft\Edge Beta\Application\msedge.exe",  "edge-beta"),
    (r"C:\Program Files\Microsoft\Edge Beta\Application\msedge.exe",        "edge-beta"),
    (r"C:\Program Files (x86)\Microsoft\Edge Dev\Application\msedge.exe",   "edge-dev"),
    (r"C:\Program Files\Microsoft\Edge Dev\Application\msedge.exe",         "edge-dev"),
    # Chromium (rare on Windows; users self-install)
    (r"C:\Program Files\Chromium\Application\chrome.exe",                    "chromium"),
    # Chrome Beta/Dev/Canary (Canary lives under user AppData)
    (r"C:\Program Files (x86)\Google\Chrome Beta\Application\chrome.exe",   "chrome-beta"),
    (r"C:\Program Files\Google\Chrome Beta\Application\chrome.exe",         "chrome-beta"),
    (r"C:\Program Files (x86)\Google\Chrome Dev\Application\chrome.exe",    "chrome-dev"),
    (r"C:\Program Files\Google\Chrome Dev\Application\chrome.exe",          "chrome-dev"),
    # Brave
    (r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe", "brave"),
    (r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",       "brave"),
    # Vivaldi
    (r"C:\Program Files\Vivaldi\Application\vivaldi.exe",                    "vivaldi"),
]

# PATH-name fallbacks (Linux/macOS mostly). Used after absolute-path
# scan misses — handles user-installed binaries in non-canonical places.
_PATH_FALLBACKS: list[tuple[str, str]] = [
    ("microsoft-edge",          "edge"),
    ("microsoft-edge-stable",   "edge"),
    ("microsoft-edge-beta",     "edge-beta"),
    ("microsoft-edge-dev",      "edge-dev"),
    ("chromium",                "chromium"),
    ("chromium-browser",        "chromium"),
    ("google-chrome-beta",      "chrome-beta"),
    ("google-chrome-dev",       "chrome-dev"),
    ("google-chrome-unstable",  "chrome-canary"),
    ("brave-browser",           "brave"),
    ("brave",                   "brave"),
    ("vivaldi",                 "vivaldi"),
    ("vivaldi-stable",          "vivaldi"),
]


def _windows_user_paths() -> list[tuple[str, str]]:
    """Chrome Canary lives under %LOCALAPPDATA%; resolve dynamically."""
    import os
    localappdata = os.environ.get("LOCALAPPDATA")
    if not localappdata:
        return []
    return [
        (str(Path(localappdata) / "Google" / "Chrome SxS" / "Application" / "chrome.exe"),
         "chrome-canary"),
    ]


def _extension_candidates() -> list[tuple[str, str]]:
    """Candidate ``(path, brand)`` pairs in picker priority order.

    Chrome for Testing comes first when frago has fetched it: it is the
    browser frago owns, so it is never the user's daily browser, it
    carries no vendor sign-in or update service, and its version is
    pinned. Everything after it is a browser the user installed, tried
    only when frago has no CfT of its own.
    """
    system = _platform.system()
    if system == "Linux":
        base = _BROWSER_CANDIDATES_LINUX
    elif system == "Darwin":
        base = _BROWSER_CANDIDATES_MACOS
    elif system == "Windows":
        base = _BROWSER_CANDIDATES_WINDOWS + _windows_user_paths()
    else:
        base = []

    cft = cft_binary()
    return ([(str(cft), "cft")] if cft else []) + list(base)


def pick_browser_for_extension() -> BrowserChoice | None:
    """Find the highest-priority Chromium-class browser usable for extension mode.

    Returns ``None`` if no compatible browser is installed.

    Skips Chrome Stable on purpose: it silently ignores ``--load-extension``
    since v137. Callers that pass ``chrome_binary=`` explicitly bypass
    this picker and may get Chrome Stable, but it will fail at runtime.
    """
    for path, brand in _extension_candidates():
        if Path(path).exists():
            return BrowserChoice(path=path, brand=brand)

    for cmd, brand in _PATH_FALLBACKS:
        found = shutil.which(cmd)
        if found:
            return BrowserChoice(path=found, brand=brand)

    return None


def list_browsers_for_extension() -> list[BrowserChoice]:
    """Return all installed Chromium-class browsers usable for extension mode.

    Useful for diagnostic CLI output. Order follows the picker's priority,
    deduped by absolute path.
    """
    candidates = _extension_candidates()

    seen: set[str] = set()
    out: list[BrowserChoice] = []
    for path, brand in candidates:
        if Path(path).exists() and path not in seen:
            seen.add(path)
            out.append(BrowserChoice(path=path, brand=brand))
    for cmd, brand in _PATH_FALLBACKS:
        found = shutil.which(cmd)
        if found and found not in seen:
            seen.add(found)
            out.append(BrowserChoice(path=found, brand=brand))
    return out


# ═════════════════════════ Browser launcher ═════════════════════════


def extension_profile_dir(brand: str) -> Path:
    """Default profile for the extension backend: the browser's own
    system user-data directory.

    The extension backend drives the real browser profile directly — no
    isolated copy. Anything the user does in that browser by hand
    (logins, saved passwords) is immediately visible to the agent, and
    vice versa. The browser (Edge by default) is assumed to be dedicated
    to agent use; the user's daily browser is a different brand.

    Falls back to the expected default location when the browser is
    installed but has never been run (the directory doesn't exist yet).

    Chrome for Testing is the exception to "the browser's own profile":
    it has no vendor-blessed profile location because frago, not an
    installer, put it on disk. frago therefore owns its profile too, at
    a path derived the same way on every machine.
    """
    import os

    if brand == "cft":
        return Path.home() / ".frago" / "profiles" / "cft" / "extension"

    found = system_profile_dir(brand)
    if found is not None:
        return found
    from ..profile_seed import SYSTEM_PROFILE_DIRS_BY_BRAND
    paths = SYSTEM_PROFILE_DIRS_BY_BRAND.get(_platform.system(), {}).get(brand)
    if not paths:
        raise RuntimeError(
            f"no known system profile location for brand {brand!r} on "
            f"{_platform.system()}; pass an explicit profile dir"
        )
    return Path(os.path.expandvars(os.path.expanduser(paths[0])))


def _apparmor_restricts_userns() -> bool:
    """Return True when the Linux kernel restricts unprivileged userns via AppArmor."""
    try:
        val = Path(
            "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
        ).read_text(encoding="utf-8").strip()
        return val == "1"
    except OSError:
        return False


def linux_needs_no_sandbox(binary: str | Path) -> bool:
    """Return True if a Linux Chromium binary cannot initialize its sandbox.

    On Ubuntu 23.10+ / 26.04 with ``kernel.apparmor_restrict_unprivileged_userns=1``,
    user-space browser binaries (such as Chrome for Testing unpacked under
    ``~/.frago/tools/chrome-for-testing``) have neither a root SUID
    ``chrome-sandbox`` nor a system ``/etc/apparmor.d/`` profile granting
    ``userns`` unless the administrator installed one. Probing ``about:blank``
    detects ``No usable sandbox`` so frago only falls back to ``--no-sandbox``
    when the kernel blocks the sandbox, keeping full sandboxing whenever an
    AppArmor profile (e.g. ``/etc/apparmor.d/frago-cft``) is active.
    """
    import os
    import stat
    import tempfile

    if _platform.system() != "Linux":
        return False
    if os.environ.get("FRAGO_NO_SANDBOX") or os.geteuid() == 0:
        return True
    if not _apparmor_restricts_userns():
        return False

    binary_path = Path(binary)
    if not binary_path.exists():
        return False

    try:
        resolved_dir = binary_path.resolve().parent
        for sb_name in ("chrome-sandbox", "chrome_sandbox"):
            sb = resolved_dir / sb_name
            if sb.exists():
                st = sb.stat()
                if st.st_uid == 0 and bool(st.st_mode & stat.S_ISUID):
                    return False
    except OSError:
        pass

    with tempfile.TemporaryDirectory(prefix="frago-sandbox-probe-") as probe_dir:
        try:
            proc = subprocess.run(
                [
                    str(binary_path),
                    f"--user-data-dir={probe_dir}",
                    "--headless=new",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--dump-dom",
                    "about:blank",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False

    err = (proc.stderr or "") + (proc.stdout or "")
    return proc.returncode != 0 and "No usable sandbox" in err


def launch_chrome_with_extension(bundle_dir: Path,
                                 user_data_dir: Path | None = None,
                                 chrome_binary: str | None = None,
                                 log_path: Path | None = None,
                                 brand: str | None = None,
                                 app_url: str | None = None,
                                 ) -> subprocess.Popen:
    """Launch Chrome with the unpacked bundle loaded.

    This is the ``start`` command for the extension backend. Chrome is
    detached so it survives the CLI process exit.

    ``app_url`` opens that page as a borderless app window instead of a
    blank tab. The agent_os stage uses it to put a visible CfT window up
    before its headless actor and camera start — see
    ``frago.desktop.broker._ensure_human_cft``.

    Browser selection: caller may pass ``chrome_binary`` to override
    (then also pass ``brand`` so first-launch profile seeding can locate
    the matching system profile). Otherwise
    :func:`pick_browser_for_extension` picks the best-fit Chromium-class
    browser. Chrome Stable is excluded by default because its
    --load-extension flag is policy-blocked.
    """
    if chrome_binary:
        binary = chrome_binary
    else:
        choice = pick_browser_for_extension()
        if not choice:
            raise RuntimeError(
                "no Chromium-class browser supports --load-extension on this "
                "system. Let frago fetch its own Chrome for Testing, or "
                "install Edge / Chromium / Chrome Beta+ / Brave / Vivaldi. "
                "Chrome Stable is not usable: it silently ignores "
                "--load-extension since v137."
            )
        binary = choice.path
        brand = brand or choice.brand
    if user_data_dir is None and brand is None:
        raise RuntimeError(
            "cannot derive a default profile without a brand — pass "
            "user_data_dir or brand alongside chrome_binary"
        )
    assert brand is not None, "brand guaranteed non-None above"
    udd = user_data_dir or extension_profile_dir(brand)
    udd.mkdir(parents=True, exist_ok=True)
    args = [
        binary,
        f"--user-data-dir={udd}",
        f"--load-extension={bundle_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--enable-logging=stderr",
        # Browser-level account sync must stay off. Signing into a Google
        # account in this browser hands extension management to sync,
        # which installs the account's own extension set and drops the
        # bridge — it is loaded from the command line, not the store, so
        # sync does not recognise it. What the caller then sees is only
        # "extension not connected", with nothing linking it back to the
        # sign-in that caused it. Signing into Google *websites* (Gmail
        # and the rest) is unaffected; this disables only the sync of
        # browser data into the profile.
        "--disable-sync",
        # Suppress Chromium's "started debugging this browser" infobar when
        # the extension attaches chrome.debugger (hidden-tab wake, background
        # screenshots, CSP fallback) across all extension-backend browsers
        # (PM-RELEASE-20261228-EXT-SILENT-DEBUGGER-1).
        "--silent-debugger-extension-api",
    ]

    if brand == "cft":
        # Suppress Chrome for Testing's "only for automated testing" channel
        # infobar without affecting non-CfT browsers
        # (PM-RELEASE-20261228-EXT-SILENT-DEBUGGER-2).
        args.append("--disable-infobars")

    if linux_needs_no_sandbox(binary):
        args.extend(["--no-sandbox", "--disable-setuid-sandbox", "--test-type"])

    # Proxy configuration is owned by the extension's Options page
    # (options/options.html -> chrome.proxy.settings). Do NOT pass
    # --proxy-server or --proxy-bypass-list on the command line: in
    # Chromium, command-line proxy flags sit above extension prefs and
    # lock chrome.proxy.settings to not_controllable, which prevents the
    # Options page from turning off the proxy or updating the bypass list.

    # A headful browser needs a window, and a window needs a tab: without
    # a URL here Chrome opens its New Tab page instead. about:blank does
    # not wake the service worker (the content script never injects into
    # it); the SW connects on its own onStartup. The service worker closes
    # stray about:blank tabs right after startup (sweepStartupBlanks) and
    # a group opening its first page takes a remaining one over
    # (launchPlaceholderTab), so this tab never lingers outside every group.
    args.append(f"--app={app_url}" if app_url else "about:blank")
    from ..extension.transport import detached_subprocess_kwargs

    stdio = subprocess.DEVNULL
    if log_path:
        stdio = open(log_path, "wb")  # noqa: SIM115 — handed to detached Popen
    return subprocess.Popen(args, stdout=stdio, stderr=stdio,
                            **detached_subprocess_kwargs(hide_window=False))
