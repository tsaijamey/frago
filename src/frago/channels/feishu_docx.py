"""Shared Feishu Docx v1 + Drive v1 collaborative decision-document engine.

Design invariants (PM-RELEASE-20261230-FEISHU-DOC-MULTISYNC-P1-1):
1. Pure Python standard library only (zero third-party runtime dependencies) so it can be
   imported both from ``frago.channels.feishu_docx`` (CLI / server / tests) AND directly as
   ``feishu_docx`` inside sandboxed ``uv run`` PEP 723 official recipes.
2. Zero proxy leakage: uses a dedicated ``ProxyHandler({})`` opener and exposes
   ``enforce_feishu_no_proxy()`` for recipe subprocesses.
3. Zero destructive rewrites after creation: never clears an existing decision board;
   cross-section moves use ``document_revision_id`` optimistic locking, deep copy (preserving
   checkboxes, highlight colors, and user-added blocks), readback verification, and safe
   in-place fallback whenever non-copyable composite blocks exist.
4. Full pagination (>500 blocks) + four-modality human input diff (checkboxes, highlights,
   added/edited text, main+subdoc comments) + group-chat irreversible strong-auth flagging.
5. Zero blank orphan docs on permission block: lightweight read-only pre-probe before creation,
   returning structured ``missing_scopes`` and L1/L2/L3 graceful degradation levels.
"""

from __future__ import annotations

import contextlib
import copy
import html
import importlib.resources
import json
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
DOCX_CHILDREN_BATCH_SIZE = 50
MAX_NATIVE_TABLE_TOTAL_ROWS = 9  # Header + <=8 data rows to avoid Feishu HTTP 400 / 1770001
MAX_NATIVE_TABLE_COLS = 6
MAX_TABLE_CELL_WORKERS = 3
SUBDOC_AUTO_SPLIT_CHARS = 1500
MERMAID_RENDER_TIMEOUT_SECONDS = 10.0

DEGRADE_L1_FULL = "L1_full_interactive"
DEGRADE_L2_READONLY = "L2_readonly_chat_reply"
DEGRADE_L3_ATTACHMENT = "L3_attachment_fallback"

SECTION_PENDING = "pending"
SECTION_IN_PROGRESS = "in_progress"
SECTION_DONE = "done"

SECTION_TITLES: dict[str, str] = {
    SECTION_PENDING: "一、待你拍板",
    SECTION_IN_PROGRESS: "二、进行中",
    SECTION_DONE: "三、已完成",
}
SECTION_OVERVIEW_TITLE = "四、一屏全景总览表"
SECTION_DETAIL_TITLE = "五、分板块详述与流程图"

STATE_TO_SECTION: dict[str, str] = {
    "pending_human": SECTION_PENDING,
    "in_progress": SECTION_IN_PROGRESS,
    "blocked": SECTION_IN_PROGRESS,
    "completed": SECTION_DONE,
    "superseded": SECTION_DONE,
}
STATE_LABELS_ZH: dict[str, str] = {
    "pending_human": "待拍板",
    "in_progress": "进行中",
    "blocked": "遇阻待确认",
    "completed": "已完成",
    "superseded": "已替代",
}

PERMISSION_BLOCK_CODES: frozenset[int] = frozenset(
    {
        99991672,  # Access denied (missing scope)
        99991668,  # Token permission denied
        1770032,   # Docx forbidden / no permission
        1063003,   # Drive permission denied
        1061004,   # Drive forbidden
        1062007,   # Permission denied
    }
)
RATE_LIMIT_CODES: frozenset[int] = frozenset(
    {
        99991400,
        99991401,
        99991429,
        1770038,
        1770039,
    }
)
REVISION_CONFLICT_CODES: frozenset[int] = frozenset(
    {
        1770006,
        1770016,
        1770064,
    }
)

# Block types that can be losslessly deep-copied into another root section.
# Composite/media blocks (table=31, image=27, file=23, view=33, quote_container=34, board=43, etc.)
# are intentionally excluded so human-pasted composite blocks NEVER risk data loss on migration.
SAFE_COPYABLE_BLOCK_TYPES: frozenset[int] = frozenset(
    {
        2,   # text
        3,   # heading1
        4,   # heading2
        5,   # heading3
        6,   # heading4
        7,   # heading5
        8,   # heading6
        9,   # heading7
        10,  # heading8
        11,  # heading9
        12,  # bullet
        13,  # ordered
        14,  # code
        15,  # quote
        17,  # todo (checkbox)
        22,  # divider
    }
)
BLOCK_TYPE_FIELD_MAP: dict[int, str] = {
    2: "text",
    3: "heading1",
    4: "heading2",
    5: "heading3",
    6: "heading4",
    7: "heading5",
    8: "heading6",
    9: "heading7",
    10: "heading8",
    11: "heading9",
    12: "bullet",
    13: "ordered",
    14: "code",
    15: "quote",
    17: "todo",
    19: "callout",
    22: "divider",
    27: "image",
    31: "table",
}
DOCX_CODE_LANG_MAP: dict[str, int] = {
    "plaintext": 1,
    "text": 1,
    "txt": 1,
    "bash": 7,
    "sh": 7,
    "shell": 7,
    "zsh": 7,
    "c": 10,
    "cpp": 9,
    "c++": 9,
    "css": 12,
    "go": 22,
    "golang": 22,
    "html": 24,
    "java": 29,
    "javascript": 30,
    "js": 30,
    "json": 28,
    "kotlin": 32,
    "markdown": 39,
    "md": 39,
    "python": 49,
    "py": 49,
    "rust": 53,
    "sql": 56,
    "swift": 60,
    "typescript": 63,
    "ts": 63,
    "xml": 66,
    "yaml": 67,
    "yml": 67,
}

# Pure string privacy sanitization patterns (matching OutboundSanitizer, zero FS access)
_MD_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(<?file://([^)\s>]+)>?\)")
_BARE_FILE_URI_RE = re.compile(r"<?file://[^\s<>)\]'\"`，。；！？、]+>?")
_PRIVACY_PREFIX_RE = re.compile(
    r"(?:^|(?<=[\s(\[「『：:,，;；]))/(?:Users|home)/[^/\s<>)\]'\"`，。；！？、]+(?:/[^\s<>)\]'\"`，。；！？、]*)*"
)
_USER_FRAGO_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+/\.frago/(?:data/)?")
_USER_HOME_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+/")
_INLINE_TOKEN_RE = re.compile(
    r"(\*\*[^*\n]+\*\*|`[^`\n]+`|\[[^\]]+\]\(https?://[^)\s]+\))"
)
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
_ITEM_HEADING_RE = re.compile(r"【([A-Za-z][A-Za-z0-9_-]{0,15})】")
_OPTION_PREFIX_RE = re.compile(r"^\[([A-Za-z][A-Za-z0-9_-]{0,15})-([A-Za-z0-9_-]{1,8})\]")
_RECEIPT_SENTINEL_RE = re.compile(r"^【执行回执\s*·\s*([A-Za-z][A-Za-z0-9_-]{0,15})｜")

_NO_PROXY_REQUIRED = (
    "open.feishu.cn",
    ".feishu.cn",
    "feishu.cn",
    "open.larksuite.com",
    ".larksuite.com",
    "localhost",
    "127.0.0.1",
    "::1",
)

_MERMAID_WKWEBVIEW_JXA = r"""
ObjC.import('Cocoa');
ObjC.import('WebKit');
ObjC.import('Foundation');

function run(argv) {
  var htmlPath = argv[0];
  var pngPath = argv[1];
  var timeoutMs = parseInt(argv[2] || '8000', 10);

  var app = $.NSApplication.sharedApplication;
  app.setActivationPolicy($.NSApplicationActivationPolicyProhibited);

  var config = $.WKWebViewConfiguration.alloc.init;
  config.websiteDataStore = $.WKWebsiteDataStore.nonPersistentDataStore;
  var rect = $.NSMakeRect(0, 0, 1400, 900);
  var webView = $.WKWebView.alloc.initWithFrameConfiguration(rect, config);

  var url = $.NSURL.fileURLWithPath(htmlPath);
  var dirUrl = url.URLByDeletingLastPathComponent;
  webView.loadFileURLAllowingReadAccessToURL(url, dirUrl);

  var deadline = Date.now() + timeoutMs;
  var title = '';
  while (Date.now() < deadline) {
    $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.05));
    var t = ObjC.unwrap(webView.title);
    if (t && (t.indexOf('DONE:') === 0 || t.indexOf('ERR:') === 0)) {
      title = t;
      break;
    }
  }
  if (!title) { return 'FAIL:timeout'; }
  if (title.indexOf('ERR:') === 0) { return 'FAIL:' + title; }

  var dims = title.slice(5).split('x');
  var w = Math.max(200, Math.min(2400, parseInt(dims[0] || '800', 10)));
  var h = Math.max(120, Math.min(2400, parseInt(dims[1] || '400', 10)));
  webView.setFrameSize($.NSMakeSize(w, h));
  $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.1));

  var snapCfg = $.WKSnapshotConfiguration.alloc.init;
  snapCfg.rect = $.NSMakeRect(0, 0, w, h);
  var done = false;
  var snapErr = '';
  webView.takeSnapshotWithConfigurationCompletionHandler(snapCfg, function(image, error) {
    if (error && !error.isNil()) {
      snapErr = ObjC.unwrap(error.localizedDescription);
    } else if (image && !image.isNil()) {
      var tiff = image.TIFFRepresentation;
      var rep = $.NSBitmapImageRep.imageRepWithData(tiff);
      var pngData = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
      pngData.writeToFileAtomically(pngPath, true);
    } else {
      snapErr = 'empty_snapshot';
    }
    done = true;
  });

  var snapDeadline = Date.now() + 4000;
  while (!done && Date.now() < snapDeadline) {
    $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.05));
  }
  if (!done) { return 'FAIL:snapshot_timeout'; }
  if (snapErr) { return 'FAIL:' + snapErr; }
  return 'OK:' + w + 'x' + h;
}
"""


def enforce_feishu_no_proxy() -> None:
    """Strip proxy env vars and ensure Feishu endpoints are listed in NO_PROXY."""
    for leaked in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        os.environ.pop(leaked, None)
    existing = [
        item.strip()
        for key in ("NO_PROXY", "no_proxy")
        for item in os.environ.get(key, "").split(",")
        if item.strip()
    ]
    merged = ",".join(dict.fromkeys([*existing, *_NO_PROXY_REQUIRED]))
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_hm() -> str:
    return datetime.now().strftime("%H:%M")


def _now_display() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def sanitize_cloud_text(text: str) -> str:
    """Pure string sanitizer: remove file:// links and local user home prefixes."""

    def _rel(raw: str) -> str:
        p = raw.strip().strip("<>")
        if p.startswith("file://"):
            p = p[len("file://") :]
        p = urllib.parse.unquote(p.split("#", 1)[0].split("?", 1)[0])
        if _USER_FRAGO_PREFIX_RE.match(p):
            p = _USER_FRAGO_PREFIX_RE.sub("", p)
        elif _USER_HOME_PREFIX_RE.match(p):
            p = _USER_HOME_PREFIX_RE.sub("", p)
        return p.lstrip("/") or "local-file"

    out = _MD_FILE_LINK_RE.sub(lambda m: m.group(1).strip() or _rel(m.group(2)), str(text or ""))
    out = _BARE_FILE_URI_RE.sub(lambda m: _rel(m.group(0)).rsplit("/", 1)[-1], out)
    out = _PRIVACY_PREFIX_RE.sub(lambda m: _rel(m.group(0)), out)
    return out


def extract_missing_scopes(body: Any) -> list[str]:
    """Extract exact Feishu Open Platform missing permission scopes from an error payload."""
    scopes: list[str] = []
    seen: set[str] = set()

    def _add(sc: Any) -> None:
        s = str(sc or "").strip()
        if s and s not in seen:
            seen.add(s)
            scopes.append(s)

    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            for v in err.get("permission_violations") or []:
                if isinstance(v, dict):
                    _add(v.get("subject") or v.get("scope") or "")
        msg = str(body.get("msg") or "")
        for m in re.findall(
            r"\b(?:im|docx|drive|docs|wiki|bitable|cardkit):[a-zA-Z0-9_.:-]+\b", msg
        ):
            _add(m)
    return scopes


class FeishuDocxError(RuntimeError):
    """Structured Feishu Docx / Drive API error."""

    def __init__(
        self,
        *,
        code: int,
        msg: str,
        http_status: int = 0,
        missing_scopes: list[str] | None = None,
        endpoint: str = "",
        raw_body: dict[str, Any] | None = None,
    ) -> None:
        self.code = int(code or 0)
        self.msg = str(msg or "")
        self.http_status = int(http_status or 0)
        self.missing_scopes = list(missing_scopes or [])
        self.endpoint = endpoint
        self.raw_body = dict(raw_body) if isinstance(raw_body, dict) else {}
        super().__init__(
            f"Feishu API error ({endpoint}): http={self.http_status}, code={self.code}, "
            f"msg={self.msg}, missing_scopes={self.missing_scopes}"
        )

    @property
    def is_permission_block(self) -> bool:
        if self.code in PERMISSION_BLOCK_CODES or self.http_status == 403:
            return True
        if self.missing_scopes:
            return True
        low = self.msg.lower()
        return (
            "access denied" in low
            or "no permission" in low
            or "permission denied" in low
            or "missing scope" in low
        )

    @property
    def is_rate_limit(self) -> bool:
        if self.http_status == 429 or self.code in RATE_LIMIT_CODES:
            return True
        low = self.msg.lower()
        return "rate limit" in low or "frequency limit" in low or "too many request" in low

    @property
    def is_revision_conflict(self) -> bool:
        if self.code in REVISION_CONFLICT_CODES:
            return True
        low = self.msg.lower()
        return "revision" in low and ("conflict" in low or "mismatch" in low or "invalid" in low)


# ============================================================================
# Bundled Mermaid-to-PNG Reuse (zero extra dependencies)
# ============================================================================


def _can_read_mermaid_dir(candidate: Path) -> tuple[Path, Path] | None:
    try:
        engine = candidate / "mermaid.min.js"
        theme = candidate / "frago-theme.js"
        if not engine.is_file() or not theme.is_file():
            return None
        with open(engine, "rb") as fh:
            if not fh.read(1):
                return None
        with open(theme, "rb") as fh:
            if not fh.read(1):
                return None
        return engine, theme
    except OSError:
        return None


def find_bundled_mermaid_assets() -> tuple[Path, Path] | None:
    """Locate package-shipped ``mermaid.min.js`` + ``frago-theme.js`` (sandbox-safe)."""
    candidates: list[Path] = []
    env_dir = (os.environ.get("FRAGO_MERMAID_ASSETS_DIR") or "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    try:
        res_dir = importlib.resources.files("frago.resources.viewer.mermaid")
        candidates.append(Path(str(res_dir)))
    except Exception:
        pass
    try:
        # Relative to src/frago/channels/feishu_docx.py -> src/frago/resources/viewer/mermaid
        here = Path(__file__).resolve()
        candidates.append(here.parents[1] / "resources" / "viewer" / "mermaid")
    except OSError:
        pass

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        hit = _can_read_mermaid_dir(cand)
        if hit is not None:
            return hit
    return None


def _build_mermaid_html(mermaid_code: str, engine_js: str, theme_js: str) -> str:
    escaped = html.escape(str(mermaid_code or ""))
    template = """<!DOCTYPE html><html><head><meta charset="utf-8">
<style>
  html, body { margin: 0; padding: 0; background: #ffffff; overflow: hidden; }
  #outer { display: inline-block; padding: 14px; background: #f6f8fa; box-sizing: border-box; }
  #card { display: inline-block; padding: 24px 30px; background: #ffffff; border: 1px solid #e6e8ec; border-radius: 12px; box-sizing: border-box; }
</style>
<script>__ENGINE_JS__</script>
<script>__THEME_JS__</script>
</head><body>
<div id="outer"><div id="card"><div class="mermaid">__MERMAID_CODE__</div></div></div>
<script>
(function () {
  try {
    var cfg = fragoMermaid.config("light");
    mermaid.initialize(cfg);
    mermaid.run({ querySelector: ".mermaid" }).then(function () {
      var svg = document.querySelector(".mermaid svg");
      if (!svg) { document.title = "ERR:empty_svg"; return; }
      fragoMermaid.postProcess(svg);
      var r = document.getElementById("outer").getBoundingClientRect();
      document.title = "DONE:" + Math.ceil(r.width) + "x" + Math.ceil(r.height);
    }, function (e) {
      document.title = "ERR:" + String((e && e.message) || e);
    });
  } catch (err) {
    document.title = "ERR:" + String((err && err.message) || err);
  }
})();
</script></body></html>"""
    return (
        template.replace("__ENGINE_JS__", engine_js)
        .replace("__THEME_JS__", theme_js)
        .replace("__MERMAID_CODE__", escaped)
    )


def _is_valid_png(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 128:
            return False
        with open(path, "rb") as fh:
            return fh.read(8) == b"\x89PNG\r\n\x1a\n"
    except OSError:
        return False


def render_mermaid_to_png_reusing_bundled(
    mermaid_code: str,
    out_png: Path,
    *,
    timeout: float = MERMAID_RENDER_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Render Mermaid diagram to PNG reusing bundled viewer JS (macOS WKWebView / Linux Chromium)."""
    code = str(mermaid_code or "").strip()
    if not code:
        return False, "empty_mermaid"
    if str(os.environ.get("FRAGO_FEISHU_DISABLE_MERMAID_IMAGE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return False, "disabled_by_env"

    assets = find_bundled_mermaid_assets()
    if assets is None:
        return False, "mermaid_assets_unavailable"

    engine_path, theme_path = assets
    try:
        engine_js = engine_path.read_text(encoding="utf-8")
        theme_js = theme_path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"asset_read_error: {exc}"

    with tempfile.TemporaryDirectory(prefix="feishu-docx-mermaid-") as td:
        tmp_dir = Path(td)
        with contextlib.suppress(OSError):
            os.chmod(tmp_dir, 0o700)
        html_path = tmp_dir / "diagram.html"
        html_path.write_text(_build_mermaid_html(code, engine_js, theme_js), encoding="utf-8")

        if platform.system() == "Darwin" and Path("/usr/bin/osascript").is_file():
            jxa_path = tmp_dir / "render.js"
            jxa_path.write_text(_MERMAID_WKWEBVIEW_JXA, encoding="utf-8")
            wait_ms = str(max(3000, int((timeout - 2.0) * 1000)))
            try:
                res = subprocess.run(
                    [
                        "/usr/bin/osascript",
                        "-l",
                        "JavaScript",
                        str(jxa_path),
                        str(html_path),
                        str(out_png),
                        wait_ms,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                out = (res.stdout or "").strip()
                if res.returncode == 0 and out.startswith("OK:") and _is_valid_png(out_png):
                    return True, out
                return False, f"wkwebview_failed: {out or (res.stderr or '')[:160]}"
            except (subprocess.TimeoutExpired, OSError) as exc:
                return False, f"wkwebview_error: {exc}"

        browser = None
        for name in (
            "chromium",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "microsoft-edge",
        ):
            found = shutil.which(name)
            if found:
                browser = found
                break
        if not browser:
            return False, "headless_browser_unavailable"

        prof_dir = tmp_dir / "prof"
        prof_dir.mkdir(mode=0o700, exist_ok=True)
        cmd = [
            browser,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-crash-reporter",
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-scrollbars",
            f"--user-data-dir={prof_dir}",
            "--force-device-scale-factor=2",
            "--window-size=1400,800",
            "--virtual-time-budget=4000",
            f"--screenshot={out_png}",
            html_path.as_uri(),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if res.returncode == 0 and _is_valid_png(out_png):
                return True, "headless_browser_ok"
            return False, f"headless_browser_failed: {(res.stderr or '')[:160]}"
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, f"headless_browser_error: {exc}"


def mermaid_to_plain_summary(mermaid_code: str) -> str:
    """Clean text-flow fallback when headless Mermaid PNG rendering is unavailable."""
    lines: list[str] = []
    for raw in str(mermaid_code or "").splitlines():
        s = raw.strip()
        if not s or s.startswith(("flowchart", "graph ", "sequenceDiagram", "stateDiagram", "classDef", "%%")):
            continue
        cleaned = re.sub(r":::[a-zA-Z0-9_-]+", "", s)
        cleaned = re.sub(r"[\[\]{}()\"]+", "", cleaned)
        cleaned = re.sub(r"\s*-->\s*", " → ", cleaned)
        cleaned = re.sub(r"\s*->\s*", " → ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned:
            lines.append(f"• {cleaned}")
    return "\n".join(lines) if lines else "（流程图待查看）"


# ============================================================================
# Docx Block Builders & Text Extraction Helpers
# ============================================================================


def parse_inline_elements(text: str) -> list[dict[str, Any]]:
    """Convert inline Markdown (**bold**, `code`, [label](https://...)) into Feishu TextElements."""
    raw = sanitize_cloud_text(text)
    if not raw:
        return [{"text_run": {"content": ""}}]

    elements: list[dict[str, Any]] = []
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(raw):
        if match.start() > pos:
            elements.append({"text_run": {"content": raw[pos : match.start()]}})
        tok = match.group(0)
        if tok.startswith("**") and tok.endswith("**"):
            elements.append(
                {
                    "text_run": {
                        "content": tok[2:-2],
                        "text_element_style": {"bold": True},
                    }
                }
            )
        elif tok.startswith("`") and tok.endswith("`"):
            elements.append(
                {
                    "text_run": {
                        "content": tok[1:-1],
                        "text_element_style": {"inline_code": True},
                    }
                }
            )
        elif tok.startswith("["):
            m_lk = re.match(r"^\[([^\]]+)\]\((https?://[^)\s]+)\)$", tok)
            if m_lk:
                elements.append(
                    {
                        "text_run": {
                            "content": m_lk.group(1),
                            "text_element_style": {"link": {"url": m_lk.group(2)}},
                        }
                    }
                )
            else:
                elements.append({"text_run": {"content": tok}})
        pos = match.end()

    if pos < len(raw):
        elements.append({"text_run": {"content": raw[pos:]}})
    return elements or [{"text_run": {"content": raw}}]


def make_heading_block(level: int, text: str) -> dict[str, Any]:
    lvl = max(1, min(9, int(level)))
    btype = 2 + lvl  # heading1=3 .. heading9=11
    field = f"heading{lvl}"
    return {"block_type": btype, field: {"elements": parse_inline_elements(text)}}


def make_text_block(text: str, *, bold: bool = False) -> dict[str, Any]:
    if bold:
        return {
            "block_type": 2,
            "text": {
                "elements": [
                    {
                        "text_run": {
                            "content": sanitize_cloud_text(text),
                            "text_element_style": {"bold": True},
                        }
                    }
                ]
            },
        }
    return {"block_type": 2, "text": {"elements": parse_inline_elements(text)}}


def make_todo_block(text: str, *, done: bool = False) -> dict[str, Any]:
    return {
        "block_type": 17,
        "todo": {
            "style": {"done": bool(done)},
            "elements": parse_inline_elements(text),
        },
    }


def make_quote_block(text: str) -> dict[str, Any]:
    return {"block_type": 15, "quote": {"elements": parse_inline_elements(text)}}


def make_bullet_block(text: str) -> dict[str, Any]:
    return {"block_type": 12, "bullet": {"elements": parse_inline_elements(text)}}


def make_divider_block() -> dict[str, Any]:
    return {"block_type": 22, "divider": {}}


def make_subdoc_link_block(
    title: str,
    doc_url: str,
    *,
    doc_token: str = "",
    use_mention_doc: bool = False,
) -> dict[str, Any]:
    """Build a link block pointing to a child subdoc (mention_doc or enterprise URL link)."""
    clean_title = sanitize_cloud_text(title) or "专项子文档"
    clean_url = str(doc_url or "").strip()
    if use_mention_doc and doc_token:
        return {
            "block_type": 2,
            "text": {
                "elements": [
                    {"text_run": {"content": "📎 详述子文档："}},
                    {
                        "mention_doc": {
                            "token": doc_token,
                            "obj_type": 22,  # docx
                            "url": clean_url,
                            "title": clean_title,
                        }
                    },
                ]
            },
        }
    return {
        "block_type": 2,
        "text": {
            "elements": [
                {"text_run": {"content": "📎 详述子文档："}},
                {
                    "text_run": {
                        "content": clean_title,
                        "text_element_style": {"bold": True, "link": {"url": clean_url}},
                    }
                },
            ]
        },
    }


def markdown_to_docx_blocks(markdown_text: str) -> list[dict[str, Any]]:
    """Convert Markdown text (excluding native tables/mermaid) into Feishu Docx v1 blocks."""
    clean = sanitize_cloud_text(markdown_text).strip()
    if not clean:
        return []
    blocks: list[dict[str, Any]] = []
    lines = clean.splitlines()
    i = 0
    n = len(lines)
    para_buf: list[str] = []

    def _flush() -> None:
        if not para_buf:
            return
        body = "\n".join(para_buf).strip()
        para_buf.clear()
        if body:
            blocks.append(make_text_block(body))

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            _flush()
            i += 1
            continue
        if stripped.startswith("```"):
            _flush()
            lang_name = stripped[3:].strip().lower()
            lang_id = DOCX_CODE_LANG_MAP.get(lang_name, 1)
            code_lines: list[str] = []
            i += 1
            while i < n:
                if lines[i].strip().startswith("```"):
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            blocks.append(
                {
                    "block_type": 14,
                    "code": {
                        "style": {"language": lang_id},
                        "elements": [{"text_run": {"content": "\n".join(code_lines) or " "}}],
                    },
                }
            )
            continue
        if re.match(r"^(?:---+|\*\*\*+|___+)$", stripped):
            _flush()
            blocks.append(make_divider_block())
            i += 1
            continue
        m_h = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if m_h:
            _flush()
            blocks.append(make_heading_block(len(m_h.group(1)), m_h.group(2).strip()))
            i += 1
            continue
        if "|" in line and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            _flush()
            headers = [c.strip() for c in line.strip().strip("|").split("|")]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                parts = [
                    f"**{headers[idx]}**：{cells[idx]}" if idx < len(headers) and headers[idx] else cells[idx]
                    for idx in range(len(cells))
                    if cells[idx]
                ]
                if parts:
                    blocks.append(make_bullet_block(" ｜ ".join(parts)))
                i += 1
            continue
        m_todo = re.match(r"^[-*+]\s+\[([ xX])\]\s+(.+)$", stripped)
        if m_todo:
            _flush()
            blocks.append(make_todo_block(m_todo.group(2).strip(), done=(m_todo.group(1).lower() == "x")))
            i += 1
            continue
        m_ul = re.match(r"^[-*+]\s+(.+)$", stripped)
        if m_ul:
            _flush()
            blocks.append(make_bullet_block(m_ul.group(1).strip()))
            i += 1
            continue
        m_ol = re.match(r"^\d+\.\s+(.+)$", stripped)
        if m_ol:
            _flush()
            blocks.append({"block_type": 13, "ordered": {"elements": parse_inline_elements(m_ol.group(1).strip())}})
            i += 1
            continue
        m_q = re.match(r"^>\s*(.+)$", stripped)
        if m_q:
            _flush()
            blocks.append(make_quote_block(m_q.group(1).strip()))
            i += 1
            continue
        para_buf.append(line)
        i += 1
    _flush()
    return blocks


def extract_block_elements(block: dict[str, Any]) -> list[dict[str, Any]]:
    """Return TextElement list from any text-bearing Docx block."""
    btype = int(block.get("block_type") or 0)
    field = BLOCK_TYPE_FIELD_MAP.get(btype)
    if not field:
        return []
    body = block.get(field)
    if not isinstance(body, dict):
        return []
    elems = body.get("elements")
    return elems if isinstance(elems, list) else []


def extract_block_text(block: dict[str, Any]) -> str:
    """Extract concatenated plain text from a Docx block."""
    parts: list[str] = []
    for elem in extract_block_elements(block):
        if not isinstance(elem, dict):
            continue
        tr = elem.get("text_run")
        if isinstance(tr, dict):
            parts.append(str(tr.get("content") or ""))
            continue
        md = elem.get("mention_doc")
        if isinstance(md, dict):
            parts.append(str(md.get("title") or md.get("url") or ""))
            continue
        mu = elem.get("mention_user")
        if isinstance(mu, dict):
            parts.append(f"@{mu.get('user_id', '')}")
    return "".join(parts)


def extract_highlighted_spans(block: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect all text runs with non-empty ``background_color`` (e.g. yellow highlight = 3)."""
    spans: list[dict[str, Any]] = []
    for elem in extract_block_elements(block):
        if not isinstance(elem, dict):
            continue
        tr = elem.get("text_run")
        if not isinstance(tr, dict):
            continue
        style = tr.get("text_element_style")
        if not isinstance(style, dict):
            continue
        bg = style.get("background_color")
        if bg not in (None, 0, "", False):
            content = str(tr.get("content") or "").strip()
            if content:
                spans.append({"text": content, "background_color": bg})
    return spans


def clone_block_for_create(block: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy a safe Docx block into a payload suitable for ``POST .../children``.

    Preserves ``todo.style.done``, ``background_color``, bold/link/code styles, and content.
    Strips server-assigned fields (``block_id``, ``parent_id``, ``children``).
    """
    btype = int(block.get("block_type") or 0)
    if btype not in SAFE_COPYABLE_BLOCK_TYPES:
        raise ValueError(f"Block type {btype} is not safely copyable for migration.")
    field = BLOCK_TYPE_FIELD_MAP[btype]
    payload: dict[str, Any] = {"block_type": btype}
    if btype == 22:
        payload["divider"] = {}
        return payload
    body = copy.deepcopy(block.get(field) or {})
    if not isinstance(body, dict):
        body = {}
    payload[field] = body
    return payload


def split_table_rows(
    headers: list[str],
    rows: list[list[str]],
    *,
    max_total_rows: int = MAX_NATIVE_TABLE_TOTAL_ROWS,
    max_cols: int = MAX_NATIVE_TABLE_COLS,
) -> list[tuple[list[str], list[list[str]]]]:
    """Chunk a table so each Feishu native table stays within <=9 total rows and <=6 cols."""
    clean_headers = [sanitize_cloud_text(h) for h in headers[:max_cols]]
    if not clean_headers:
        return []
    col_count = len(clean_headers)
    max_data_rows = max(1, max_total_rows - 1)
    norm_rows: list[list[str]] = []
    for row in rows:
        padded = [sanitize_cloud_text(c) for c in list(row)[:col_count]]
        while len(padded) < col_count:
            padded.append("")
        norm_rows.append(padded)
    if not norm_rows:
        return [(clean_headers, [[""] * col_count])]
    chunks: list[tuple[list[str], list[list[str]]]] = []
    for start in range(0, len(norm_rows), max_data_rows):
        chunks.append((clean_headers, norm_rows[start : start + max_data_rows]))
    return chunks


# ============================================================================
# Low-Level Feishu Docx / Drive HTTP Client
# ============================================================================


class FeishuDocxClient:
    """Stdlib-only Feishu Docx v1 + Drive v1 client with retry, pagination, and proxy bypass."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        api_base: str = FEISHU_API_BASE,
        timeout: float = 15.0,
        max_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
        opener: Any | None = None,
    ) -> None:
        self.app_id = str(app_id or "").strip()
        self.app_secret = str(app_secret or "").strip()
        self.api_base = api_base.rstrip("/")
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self._sleep = sleep_fn
        # Dedicated direct opener bypasses OS/env HTTP proxies cleanly.
        self._opener = opener if opener is not None else urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        )
        self._token: str = ""
        self._token_expires_at: float = 0.0

    def _get_tenant_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token
        if not self.app_id or not self.app_secret:
            raise FeishuDocxError(
                code=99991663,
                msg="Missing app_id or app_secret",
                http_status=401,
                endpoint="/auth/v3/tenant_access_token/internal",
            )
        body = self._raw_request(
            "POST",
            "/auth/v3/tenant_access_token/internal",
            payload={"app_id": self.app_id, "app_secret": self.app_secret},
            auth=False,
        )
        tok = str(body.get("tenant_access_token") or "").strip()
        if not tok:
            raise FeishuDocxError(
                code=int(body.get("code") or -1),
                msg=str(body.get("msg") or "Empty tenant_access_token"),
                endpoint="/auth/v3/tenant_access_token/internal",
                raw_body=body,
            )
        expire = int(body.get("expire") or 7200)
        self._token = tok
        self._token_expires_at = now + max(120, expire)
        return tok

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.api_base}{path}"
        if query:
            clean_q = {k: str(v) for k, v in query.items() if v is not None and v != ""}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"

        attempt = 0
        while True:
            headers: dict[str, str] = {"Accept": "application/json"}
            if auth:
                headers["Authorization"] = f"Bearer {self._get_tenant_token()}"
            data: bytes | None = None
            if raw_body is not None:
                data = raw_body
                if content_type:
                    headers["Content-Type"] = content_type
            elif payload is not None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=utf-8"

            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            http_status = 0
            resp_text = ""
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    http_status = int(getattr(resp, "status", 200))
                    resp_text = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as err:
                http_status = int(err.code)
                try:
                    resp_text = err.read().decode("utf-8", errors="replace")
                except Exception:
                    resp_text = str(err)
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                if attempt < self.max_retries:
                    attempt += 1
                    self._sleep(min(4.0, 0.4 * (2 ** (attempt - 1))))
                    continue
                raise FeishuDocxError(
                    code=-1,
                    msg=f"Network error: {err}",
                    http_status=0,
                    endpoint=path,
                ) from err

            try:
                parsed = json.loads(resp_text) if resp_text.strip() else {}
            except json.JSONDecodeError:
                parsed = {"code": -1, "msg": resp_text[:300]}

            api_code = int(parsed.get("code") or 0) if isinstance(parsed, dict) else -1
            if 200 <= http_status < 300 and api_code == 0:
                return parsed if isinstance(parsed, dict) else {}

            api_err = FeishuDocxError(
                code=api_code,
                msg=str(parsed.get("msg") or f"HTTP {http_status}") if isinstance(parsed, dict) else f"HTTP {http_status}",
                http_status=http_status,
                missing_scopes=extract_missing_scopes(parsed),
                endpoint=path,
                raw_body=parsed if isinstance(parsed, dict) else {},
            )

            # Retry rate-limit (429 / Feishu throttling) and transient 5xx
            if (api_err.is_rate_limit or http_status >= 500) and attempt < self.max_retries:
                attempt += 1
                self._sleep(min(8.0, 0.5 * (2 ** (attempt - 1))))
                continue
            raise api_err

    # ── Pre-probe, Folder & Document Lifecycle ─────────────────────────────

    def probe_docx_capability(self, folder_token: str = "") -> dict[str, Any]:
        """Lightweight read-only permission probe before creating any cloud doc.

        Guarantees zero blank orphan documents are created when app lacks Drive/Docx scopes.
        """
        try:
            if folder_token:
                body = self._raw_request(
                    "GET",
                    f"/drive/explorer/v2/folder/{folder_token}/meta",
                )
            else:
                body = self._raw_request("GET", "/drive/explorer/v2/root_folder/meta")
            data = body.get("data") if isinstance(body, dict) else {}
            return {
                "ok": True,
                "folder_token": str((data or {}).get("token") or folder_token or ""),
                "missing_scopes": [],
                "error_code": 0,
            }
        except FeishuDocxError as err:
            if err.is_permission_block:
                return {
                    "ok": False,
                    "permission_blocked": True,
                    "folder_token": "",
                    "missing_scopes": err.missing_scopes
                    or ["docx:document", "drive:drive"],
                    "error_code": err.code,
                    "error_msg": err.msg,
                }
            raise

    def ensure_managed_folder(
        self,
        *,
        workspace_name: str = "Frago 工作区",
        subdir_name: str = "",
        parent_folder_token: str = "",
    ) -> dict[str, Any]:
        """Idempotently locate or create ``Frago 工作区[/<subdir>]`` in bot Drive."""
        root_tok = str(parent_folder_token or "").strip()
        if not root_tok:
            probe = self.probe_docx_capability()
            if not probe.get("ok"):
                return probe
            root_tok = str(probe.get("folder_token") or "")

        def _find_or_create(parent_tok: str, name: str) -> str:
            if not name:
                return parent_tok
            # List existing children (paginated)
            page_token = ""
            while True:
                q: dict[str, Any] = {"folder_token": parent_tok, "page_size": 100}
                if page_token:
                    q["page_token"] = page_token
                body = self._raw_request("GET", "/drive/v1/files", query=q)
                data = body.get("data") or {}
                for item in data.get("files") or []:
                    if (
                        isinstance(item, dict)
                        and item.get("type") == "folder"
                        and str(item.get("name") or "").strip() == name
                    ):
                        tok = str(item.get("token") or "").strip()
                        if tok:
                            return tok
                if not data.get("has_more"):
                    break
                page_token = str(data.get("next_page_token") or "").strip()
                if not page_token:
                    break
            created = self._raw_request(
                "POST",
                "/drive/v1/files/create_folder",
                payload={"name": name, "folder_token": parent_tok},
            )
            return str(((created.get("data") or {}).get("token")) or parent_tok).strip()

        try:
            ws_tok = _find_or_create(root_tok, workspace_name)
            final_tok = _find_or_create(ws_tok, subdir_name) if subdir_name else ws_tok
            return {"ok": True, "folder_token": final_tok, "missing_scopes": []}
        except FeishuDocxError as err:
            # If folder creation is restricted while root is usable, gracefully keep root_tok
            if err.is_permission_block and root_tok:
                return {
                    "ok": True,
                    "folder_token": root_tok,
                    "folder_degraded": True,
                    "missing_scopes": err.missing_scopes,
                }
            raise

    def create_document(self, title: str, *, folder_token: str = "") -> tuple[str, str]:
        payload: dict[str, Any] = {"title": sanitize_cloud_text(title) or "多事务决策看板"}
        if folder_token:
            payload["folder_token"] = folder_token
        body = self._raw_request("POST", "/docx/v1/documents", payload=payload)
        doc = ((body.get("data") or {}).get("document")) or {}
        doc_token = str(doc.get("document_id") or "").strip()
        if not doc_token:
            raise FeishuDocxError(
                code=-1,
                msg="create_document succeeded without document_id",
                endpoint="/docx/v1/documents",
                raw_body=body,
            )
        doc_url = self.resolve_doc_url(doc_token)
        return doc_token, doc_url

    def resolve_doc_url(self, doc_token: str) -> str:
        """Query real enterprise-domain doc URL via Drive metadata; fall back to feishu.cn."""
        fallback = f"https://feishu.cn/docx/{doc_token}"
        try:
            body = self._raw_request(
                "POST",
                "/drive/v1/metas/batch_query",
                query={"user_id_type": "open_id"},
                payload={
                    "request_docs": [{"doc_token": doc_token, "doc_type": "docx"}],
                    "with_url": True,
                },
            )
            metas = ((body.get("data") or {}).get("metas")) or []
            for m in metas:
                if isinstance(m, dict):
                    url = str(m.get("url") or "").strip()
                    if url:
                        return url
        except FeishuDocxError:
            pass
        return fallback

    def get_document_meta(self, doc_token: str) -> dict[str, Any]:
        body = self._raw_request("GET", f"/docx/v1/documents/{doc_token}")
        doc = ((body.get("data") or {}).get("document")) or {}
        return {
            "document_id": str(doc.get("document_id") or doc_token),
            "revision_id": int(doc.get("revision_id") or 1),
            "title": str(doc.get("title") or ""),
        }

    # ── Collaborator Permission Granting (Three-Tier + Q2=A Default) ──────

    def _add_permission_member(
        self,
        doc_token: str,
        *,
        member_type: str,
        member_id: str,
        perm: str,
    ) -> None:
        self._raw_request(
            "POST",
            f"/drive/v1/permissions/{doc_token}/members",
            query={"type": "docx", "need_notification": "false"},
            payload={
                "member_type": member_type,
                "member_id": member_id,
                "perm": perm,
            },
        )

    def _patch_public_permission(
        self,
        doc_token: str,
        *,
        link_share_entity: str,
    ) -> None:
        self._raw_request(
            "PATCH",
            f"/drive/v1/permissions/{doc_token}/public",
            query={"type": "docx"},
            payload={
                "external_access_entity": "closed",
                "link_share_entity": link_share_entity,
            },
        )

    def grant_collaborator_permissions(
        self,
        doc_token: str,
        *,
        chat_type: str,
        chat_id: str = "",
        sender_open_id: str = "",
        editors: list[str] | None = None,
    ) -> dict[str, Any]:
        """Grant edit/checkbox permissions per Q2=A policy with L1/L2 graceful degradation.

        - 1v1 p2p: always grant ``sender_open_id`` ``full_access`` (fallback ``edit``).
          If member grant is blocked (or ``sender_open_id`` is missing), NEVER escalate to
          ``tenant_editable``; strictly degrade to L2 read-only (``editable=False``).
        - group (default): grant ``openchat`` ``edit`` so all group members can check/annotate;
          if blocked, fall back to ``tenant_editable`` (L1) -> ``tenant_readable`` (L2).
        - group (``editors`` specified): grant ``openchat`` ``view`` + each editor ``edit``.
          If editor grant fails (``editor_ok == 0``), NEVER escalate to ``tenant_editable``;
          strictly degrade to L2 read-only (``editable=False``) with explicit ``missing_scopes``.
        """
        ctype = str(chat_type or "group").strip().lower()
        clean_editors = [str(e).strip() for e in (editors or []) if str(e).strip()]
        missing_scopes: list[str] = []
        granted: list[dict[str, str]] = []
        errors: list[str] = []
        allow_tenant_editable_fallback = False

        def _collect_err(err: FeishuDocxError) -> None:
            for sc in err.missing_scopes:
                if sc not in missing_scopes:
                    missing_scopes.append(sc)
            errors.append(f"{err.code}:{err.msg}")

        def _ensure_scope(scope: str) -> None:
            if scope not in missing_scopes:
                missing_scopes.append(scope)

        if ctype == "p2p":
            target_oid = str(sender_open_id or "").strip()
            if target_oid:
                try:
                    self._add_permission_member(
                        doc_token,
                        member_type="openid",
                        member_id=target_oid,
                        perm="full_access",
                    )
                    granted.append({"member_type": "openid", "member_id": target_oid, "perm": "full_access"})
                    return {
                        "degrade_level": DEGRADE_L1_FULL,
                        "editable": True,
                        "permission_mode": "p2p_full_access",
                        "granted": granted,
                        "missing_scopes": [],
                    }
                except FeishuDocxError as err:
                    _collect_err(err)
                    try:
                        self._add_permission_member(
                            doc_token,
                            member_type="openid",
                            member_id=target_oid,
                            perm="edit",
                        )
                        granted.append({"member_type": "openid", "member_id": target_oid, "perm": "edit"})
                        return {
                            "degrade_level": DEGRADE_L1_FULL,
                            "editable": True,
                            "permission_mode": "p2p_edit",
                            "granted": granted,
                            "missing_scopes": missing_scopes,
                        }
                    except FeishuDocxError as err2:
                        _collect_err(err2)
            # 1v1 p2p MUST NEVER escalate to tenant-wide editable link sharing
            _ensure_scope("docs:permission.member:create")
        else:
            if clean_editors:
                chat_view_ok = False
                if chat_id:
                    try:
                        self._add_permission_member(
                            doc_token,
                            member_type="openchat",
                            member_id=chat_id,
                            perm="view",
                        )
                        granted.append({"member_type": "openchat", "member_id": chat_id, "perm": "view"})
                        chat_view_ok = True
                    except FeishuDocxError as err:
                        _collect_err(err)
                editor_ok = 0
                for oid in clean_editors:
                    try:
                        self._add_permission_member(
                            doc_token,
                            member_type="openid",
                            member_id=oid,
                            perm="edit",
                        )
                        granted.append({"member_type": "openid", "member_id": oid, "perm": "edit"})
                        editor_ok += 1
                    except FeishuDocxError as err:
                        _collect_err(err)
                if editor_ok > 0:
                    return {
                        "degrade_level": DEGRADE_L1_FULL,
                        "editable": True,
                        "permission_mode": "group_narrowed_editors",
                        "chat_view_granted": chat_view_ok,
                        "granted": granted,
                        "missing_scopes": missing_scopes,
                    }
                # Explicit --editors narrowing failed: NEVER escalate to tenant_editable!
                _ensure_scope("docs:permission.member:create")
                if chat_view_ok:
                    return {
                        "degrade_level": DEGRADE_L2_READONLY,
                        "editable": False,
                        "permission_mode": "narrowed_editors_degraded_readonly",
                        "chat_view_granted": True,
                        "granted": granted,
                        "missing_scopes": missing_scopes,
                        "errors": errors,
                    }
            else:
                allow_tenant_editable_fallback = True
                if chat_id:
                    try:
                        self._add_permission_member(
                            doc_token,
                            member_type="openchat",
                            member_id=chat_id,
                            perm="edit",
                        )
                        granted.append({"member_type": "openchat", "member_id": chat_id, "perm": "edit"})
                        return {
                            "degrade_level": DEGRADE_L1_FULL,
                            "editable": True,
                            "permission_mode": "group_default_edit",
                            "granted": granted,
                            "missing_scopes": [],
                        }
                    except FeishuDocxError as err:
                        _collect_err(err)

        # Fallback: tenant link sharing.
        # Only default group chats (no explicit --editors, not 1v1 p2p) may fall back to tenant_editable.
        if allow_tenant_editable_fallback:
            try:
                self._patch_public_permission(doc_token, link_share_entity="tenant_editable")
                return {
                    "degrade_level": DEGRADE_L1_FULL,
                    "editable": True,
                    "permission_mode": "tenant_editable_fallback",
                    "granted": granted,
                    "missing_scopes": missing_scopes,
                    "errors": errors,
                }
            except FeishuDocxError as err:
                _collect_err(err)

        readonly_mode = (
            "narrowed_editors_degraded_readonly"
            if (ctype != "p2p" and clean_editors)
            else ("p2p_degraded_readonly" if ctype == "p2p" else "tenant_readable_degraded")
        )
        try:
            self._patch_public_permission(doc_token, link_share_entity="tenant_readable")
            _ensure_scope("docs:permission.member:create")
            return {
                "degrade_level": DEGRADE_L2_READONLY,
                "editable": False,
                "permission_mode": readonly_mode,
                "granted": granted,
                "missing_scopes": missing_scopes,
                "errors": errors,
            }
        except FeishuDocxError as err:
            _collect_err(err)

        _ensure_scope("docs:permission.member:create")
        _ensure_scope("docs:permission.setting:write_only")
        return {
            "degrade_level": DEGRADE_L2_READONLY,
            "editable": False,
            "permission_mode": "permission_grant_blocked",
            "granted": granted,
            "missing_scopes": missing_scopes,
            "errors": errors,
        }

    # ── Block CRUD, Pagination & Comments ──────────────────────────────────

    def list_all_blocks(self, doc_token: str) -> list[dict[str, Any]]:
        """Paginate through ALL blocks in a Docx document (fixes 500-block truncation)."""
        blocks: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        while True:
            q: dict[str, Any] = {"page_size": 500, "document_revision_id": -1}
            if page_token:
                q["page_token"] = page_token
            body = self._raw_request("GET", f"/docx/v1/documents/{doc_token}/blocks", query=q)
            data = body.get("data") or {}
            items = data.get("items") or []
            if isinstance(items, list):
                blocks.extend(b for b in items if isinstance(b, dict))
            if not data.get("has_more"):
                break
            next_tok = str(data.get("page_token") or "").strip()
            if not next_tok or next_tok in seen_tokens:
                break
            seen_tokens.add(next_tok)
            page_token = next_tok
        return blocks

    def list_comments(self, doc_token: str) -> tuple[list[dict[str, Any]], str]:
        """Fetch paginated document comments; gracefully skip on missing scope."""
        comments: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        try:
            while True:
                q: dict[str, Any] = {"file_type": "docx", "page_size": 100}
                if page_token:
                    q["page_token"] = page_token
                body = self._raw_request("GET", f"/drive/v1/files/{doc_token}/comments", query=q)
                data = body.get("data") or {}
                items = data.get("items") or []
                if isinstance(items, list):
                    comments.extend(c for c in items if isinstance(c, dict))
                if not data.get("has_more"):
                    break
                next_tok = str(data.get("page_token") or "").strip()
                if not next_tok or next_tok in seen_tokens:
                    break
                seen_tokens.add(next_tok)
                page_token = next_tok
            return comments, ""
        except FeishuDocxError as err:
            if err.is_permission_block:
                scopes = ",".join(err.missing_scopes or ["drive:file.comment:readonly"])
                return [], f"missing_scope:{scopes}"
            return [], f"comment_read_error:{err.code}"

    def create_children(
        self,
        doc_token: str,
        parent_block_id: str,
        children: list[dict[str, Any]],
        *,
        index: int = -1,
        document_revision_id: int = -1,
    ) -> tuple[list[dict[str, Any]], int]:
        """Insert children in batches of <=50; returns ``(created_blocks, latest_revision_id)``."""
        if not children:
            return [], document_revision_id
        created: list[dict[str, Any]] = []
        rev = int(document_revision_id)
        cur_index = int(index)
        for offset in range(0, len(children), DOCX_CHILDREN_BATCH_SIZE):
            batch = children[offset : offset + DOCX_CHILDREN_BATCH_SIZE]
            payload: dict[str, Any] = {"children": batch}
            if cur_index >= 0:
                payload["index"] = cur_index
            body = self._raw_request(
                "POST",
                f"/docx/v1/documents/{doc_token}/blocks/{parent_block_id}/children",
                query={"document_revision_id": rev},
                payload=payload,
            )
            data = body.get("data") or {}
            batch_created = data.get("children") or []
            if isinstance(batch_created, list):
                created.extend(c for c in batch_created if isinstance(c, dict))
            if data.get("document_revision_id") is not None:
                rev = int(data["document_revision_id"])
            if cur_index >= 0:
                cur_index += len(batch)
        return created, rev

    def patch_block_text(
        self,
        doc_token: str,
        block_id: str,
        elements: list[dict[str, Any]],
        *,
        document_revision_id: int = -1,
    ) -> int:
        body = self._raw_request(
            "PATCH",
            f"/docx/v1/documents/{doc_token}/blocks/{block_id}",
            query={"document_revision_id": int(document_revision_id)},
            payload={"update_text_elements": {"elements": elements}},
        )
        data = body.get("data") or {}
        if data.get("document_revision_id") is not None:
            return int(data["document_revision_id"])
        return document_revision_id

    def delete_children_range(
        self,
        doc_token: str,
        parent_block_id: str,
        start_index: int,
        end_index: int,
        *,
        document_revision_id: int = -1,
    ) -> int:
        body = self._raw_request(
            "DELETE",
            f"/docx/v1/documents/{doc_token}/blocks/{parent_block_id}/children/batch_delete",
            query={"document_revision_id": int(document_revision_id)},
            payload={"start_index": int(start_index), "end_index": int(end_index)},
        )
        data = body.get("data") or {}
        if data.get("document_revision_id") is not None:
            return int(data["document_revision_id"])
        return document_revision_id

    def insert_callout_block(
        self,
        doc_token: str,
        parent_block_id: str,
        text: str,
        *,
        background_color: int = 2,
        border_color: int = 2,
        emoji_id: str = "bulb",
        index: int = -1,
    ) -> tuple[str, str]:
        """Insert a native Callout container (block_type=19) and fill its child text block."""
        created, _ = self.create_children(
            doc_token,
            parent_block_id,
            [
                {
                    "block_type": 19,
                    "callout": {
                        "background_color": background_color,
                        "border_color": border_color,
                        "emoji_id": emoji_id,
                    },
                }
            ],
            index=index,
        )
        if not created:
            return "", ""
        callout_id = str(created[0].get("block_id") or "")
        text_children, _ = self.create_children(
            doc_token,
            callout_id,
            [make_text_block(text)],
            index=0,
        )
        text_block_id = str(text_children[0].get("block_id") or "") if text_children else ""
        return callout_id, text_block_id

    def insert_native_table(
        self,
        doc_token: str,
        parent_block_id: str,
        headers: list[str],
        rows: list[list[str]],
        *,
        index: int = -1,
        max_total_rows: int = MAX_NATIVE_TABLE_TOTAL_ROWS,
        max_cols: int = MAX_NATIVE_TABLE_COLS,
    ) -> list[str]:
        """Two-step zero-blank-line native table writer (auto-splits >9 total rows)."""
        chunks = split_table_rows(
            headers,
            rows,
            max_total_rows=max_total_rows,
            max_cols=max_cols,
        )
        table_ids: list[str] = []
        cur_index = int(index)
        for chunk_idx, (c_headers, c_rows) in enumerate(chunks):
            if len(chunks) > 1:
                self.create_children(
                    doc_token,
                    parent_block_id,
                    [make_text_block(f"总览表（{chunk_idx + 1}/{len(chunks)}）", bold=True)],
                    index=cur_index,
                )
                if cur_index >= 0:
                    cur_index += 1
            all_rows = [c_headers, *c_rows]
            row_size = len(all_rows)
            col_size = len(c_headers)
            created, _ = self.create_children(
                doc_token,
                parent_block_id,
                [
                    {
                        "block_type": 31,
                        "table": {
                            "property": {
                                "row_size": row_size,
                                "column_size": col_size,
                                "header_row": True,
                            }
                        },
                    }
                ],
                index=cur_index,
            )
            if cur_index >= 0:
                cur_index += 1
            if not created:
                continue
            tbl = created[0]
            table_id = str(tbl.get("block_id") or "")
            table_ids.append(table_id)
            cell_ids = list(((tbl.get("table") or {}).get("cells")) or [])
            if not cell_ids:
                continue

            # Step 2: Fetch existing default empty text child of each cell, then PATCH
            all_blocks = self.list_all_blocks(doc_token)
            by_id = {str(b.get("block_id") or ""): b for b in all_blocks}
            patch_jobs: list[tuple[str, list[dict[str, Any]]]] = []
            for flat_idx, cell_id in enumerate(cell_ids):
                r_idx = flat_idx // col_size
                c_idx = flat_idx % col_size
                if r_idx >= row_size or c_idx >= col_size:
                    continue
                cell_text = all_rows[r_idx][c_idx]
                cell_blk = by_id.get(str(cell_id)) or {}
                child_ids = list(cell_blk.get("children") or [])
                if not child_ids:
                    continue
                text_blk_id = str(child_ids[0])
                elems = (
                    [
                        {
                            "text_run": {
                                "content": cell_text,
                                "text_element_style": {"bold": True},
                            }
                        }
                    ]
                    if r_idx == 0
                    else parse_inline_elements(cell_text)
                )
                patch_jobs.append((text_blk_id, elems))

            if len(patch_jobs) <= 1:
                for tid, elems in patch_jobs:
                    self.patch_block_text(doc_token, tid, elems)
            else:
                with ThreadPoolExecutor(max_workers=MAX_TABLE_CELL_WORKERS) as pool:
                    futs = [
                        pool.submit(self.patch_block_text, doc_token, tid, elems)
                        for tid, elems in patch_jobs
                    ]
                    for fut in as_completed(futs):
                        fut.result()
        return table_ids

    def _upload_media_for_docx_image(
        self,
        image_block_id: str,
        png_bytes: bytes,
        *,
        file_name: str = "diagram.png",
    ) -> str:
        boundary = f"----FragoFeishuBoundary{uuid.uuid4().hex}"
        mime = mimetypes.guess_type(file_name)[0] or "image/png"
        parts: list[bytes] = []

        def _add_field(name: str, val: str) -> None:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{val}\r\n"
                ).encode()
            )

        _add_field("file_name", file_name)
        _add_field("parent_type", "docx_image")
        _add_field("parent_node", image_block_id)
        _add_field("size", str(len(png_bytes)))
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode()
        )
        parts.append(png_bytes)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        raw_body = b"".join(parts)

        body = self._raw_request(
            "POST",
            "/drive/v1/medias/upload_all",
            raw_body=raw_body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        file_token = str(((body.get("data") or {}).get("file_token")) or "").strip()
        if not file_token:
            raise FeishuDocxError(
                code=-1,
                msg="upload_all returned empty file_token",
                endpoint="/drive/v1/medias/upload_all",
                raw_body=body,
            )
        return file_token

    def insert_image_block(
        self,
        doc_token: str,
        parent_block_id: str,
        png_bytes: bytes,
        *,
        file_name: str = "diagram.png",
        index: int = -1,
    ) -> str:
        """Three-step Feishu Docx image embed: create empty image block -> upload_all -> replace_image."""
        created, _ = self.create_children(
            doc_token,
            parent_block_id,
            [{"block_type": 27, "image": {}}],
            index=index,
        )
        if not created:
            return ""
        img_block_id = str(created[0].get("block_id") or "")
        file_token = self._upload_media_for_docx_image(
            img_block_id,
            png_bytes,
            file_name=file_name,
        )
        self._raw_request(
            "PATCH",
            f"/docx/v1/documents/{doc_token}/blocks/{img_block_id}",
            query={"document_revision_id": -1},
            payload={"replace_image": {"token": file_token}},
        )
        return img_block_id


# ============================================================================
# High-Level Three-Section Collaborative Decision Board Engine
# ============================================================================


def _priority_rank(priority: str) -> int:
    return {"high": 0, "medium": 1, "normal": 1, "low": 2}.get(
        str(priority or "normal").strip().lower(), 1
    )


def _format_callout_summary(
    summary_window: str,
    counts: dict[str, int],
    *,
    degrade_level: str = DEGRADE_L1_FULL,
) -> str:
    win = sanitize_cloud_text(summary_window) or _now_display()
    guide = (
        "打开只看第一节：直接勾选复选框或在下方高亮写自定义指令，完成后回聊天发一句「看文档」即可。"
        if degrade_level == DEGRADE_L1_FULL
        else "当前为只读降级视图：请审阅各编号选项后直接在飞书聊天回复编号（如 D1-A, D2-B）。"
    )
    return (
        f"统计窗口：{win} ｜ "
        f"待你拍板 {counts.get(SECTION_PENDING, 0)} 项 ｜ "
        f"进行中 {counts.get(SECTION_IN_PROGRESS, 0)} 项 ｜ "
        f"已完成 {counts.get(SECTION_DONE, 0)} 项\n"
        f"{guide}"
    )


def _build_item_cluster_blocks(
    item: dict[str, Any],
    *,
    subdoc_info: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    item_key = str(item.get("item_key") or "D1").strip()
    title = sanitize_cloud_text(str(item.get("title") or item_key))
    state = str(item.get("state") or "pending_human").strip().lower()
    summary = sanitize_cloud_text(str(item.get("summary") or "").strip())
    priority = str(item.get("priority") or "normal").strip().lower()
    irreversible = bool(item.get("irreversible", False))

    prio_tag = " [高优]" if priority == "high" else ""
    risk_tag = " [高危不可逆·群聊须强授权]" if irreversible else ""
    blocks: list[dict[str, Any]] = [
        make_heading_block(3, f"【{item_key}】{title}{prio_tag}{risk_tag}")
    ]
    if summary:
        blocks.append(make_text_block(summary))

    options = item.get("options") or []
    pre_selected = str(item.get("selected_option") or "").strip()
    for opt in options:
        if not isinstance(opt, dict):
            continue
        okey = str(opt.get("key") or "").strip()
        label = sanitize_cloud_text(str(opt.get("label") or "").strip())
        effect = sanitize_cloud_text(str(opt.get("effect") or "").strip())
        rec = bool(opt.get("recommended", False))
        opt_irrev = bool(opt.get("irreversible", False))
        done = bool(opt.get("done", False)) or (
            state != "pending_human" and bool(pre_selected) and pre_selected == okey
        )
        prefix = f"[{item_key}-{okey}] " if okey else ""
        rec_tag = "（推荐）" if rec else ""
        irrev_tag = "（不可逆）" if opt_irrev else ""
        line = f"{prefix}{label}{rec_tag}{irrev_tag}"
        if effect:
            line += f" —— {effect}"
        blocks.append(make_todo_block(line, done=done))

    if subdoc_info and subdoc_info.get("doc_url"):
        blocks.append(
            make_subdoc_link_block(
                subdoc_info.get("title") or f"{item_key} 详述子文档",
                subdoc_info["doc_url"],
                doc_token=subdoc_info.get("doc_token", ""),
            )
        )

    receipt = sanitize_cloud_text(str(item.get("receipt") or "").strip())
    if receipt or state != "pending_human":
        st_label = STATE_LABELS_ZH.get(state, state)
        blocks.append(
            make_quote_block(
                f"【执行回执 · {item_key}｜{st_label} · {_now_hm()}】{receipt or '已登记状态更新。'}"
            )
        )
    return blocks


def _build_entry_message_preview(
    *,
    title: str,
    doc_url: str,
    degrade_level: str,
    items: list[dict[str, Any]],
    missing_scopes: list[str] | None = None,
) -> str:
    pending = sorted(
        [it for it in items if STATE_TO_SECTION.get(str(it.get("state") or "pending_human"), SECTION_PENDING) == SECTION_PENDING],
        key=lambda x: _priority_rank(str(x.get("priority") or "normal")),
    )
    in_prog = [
        it for it in items if STATE_TO_SECTION.get(str(it.get("state") or "pending_human"), SECTION_PENDING) == SECTION_IN_PROGRESS
    ]
    done = [
        it for it in items if STATE_TO_SECTION.get(str(it.get("state") or "pending_human"), SECTION_PENDING) == SECTION_DONE
    ]

    if degrade_level == DEGRADE_L1_FULL:
        perm_line = "已为你开通完整编辑与勾选权限。"
        action_line = "点开文档顶部直接勾选或高亮写批注（写完回一句「看文档」），或直接在这里回编号（如 D1-A, D2-B）。"
    else:
        scopes_str = "、".join(missing_scopes or [])
        perm_line = (
            f"当前为只读视图（缺权限：{scopes_str}），请直接在这里回复编号。"
            if scopes_str
            else "当前为只读视图，请直接在这里回复编号。"
        )
        action_line = "请审阅文档后直接在这里回复编号（如 D1-A, D2-B）。"

    lines = [
        f"[{sanitize_cloud_text(title)}]({doc_url})",
        perm_line,
        f"看板概况：待你拍板 {len(pending)} 项 ｜ 进行中 {len(in_prog)} 项 ｜ 已完成 {len(done)} 项",
    ]
    if pending:
        lines.append("重点待拍板（Top 3）：")
        for it in pending[:3]:
            ik = str(it.get("item_key") or "")
            ititle = sanitize_cloud_text(str(it.get("title") or ""))
            rec_opt = next(
                (o for o in (it.get("options") or []) if isinstance(o, dict) and o.get("recommended")),
                None,
            )
            rec_hint = (
                f"（推荐 {ik}-{rec_opt.get('key')}：{sanitize_cloud_text(str(rec_opt.get('label') or ''))}）"
                if rec_opt
                else ""
            )
            lines.append(f"- {ik} {ititle}{rec_hint}")
        if len(pending) > 3:
            rest_keys = [str(it.get("item_key") or "") for it in pending[3:] if it.get("item_key")]
            lines.append(f"- 其余 {len(pending) - 3} 项（{', '.join(rest_keys)}）见文档第一节")
    lines.append(action_line)
    return "\n".join(lines)


def _index_root_children(doc_token: str, blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    by_id = {str(b.get("block_id") or ""): b for b in blocks if b.get("block_id")}
    root = by_id.get(doc_token)
    if root is None:
        root = next((b for b in blocks if int(b.get("block_type") or 0) == 1), None)
    if root is None:
        return [], by_id
    ordered: list[dict[str, Any]] = []
    for cid in root.get("children") or []:
        blk = by_id.get(str(cid))
        if blk is not None:
            ordered.append(blk)
    return ordered, by_id


def _locate_sections(root_children: list[dict[str, Any]]) -> dict[str, int]:
    """Locate root child indices for the 5 canonical section headings by semantic prefix."""
    indices: dict[str, int] = {}
    for idx, blk in enumerate(root_children):
        if int(blk.get("block_type") or 0) not in (3, 4):
            continue
        txt = extract_block_text(blk).strip()
        if txt.startswith(SECTION_TITLES[SECTION_PENDING]):
            indices[SECTION_PENDING] = idx
        elif txt.startswith(SECTION_TITLES[SECTION_IN_PROGRESS]):
            indices[SECTION_IN_PROGRESS] = idx
        elif txt.startswith(SECTION_TITLES[SECTION_DONE]):
            indices[SECTION_DONE] = idx
        elif txt.startswith(SECTION_OVERVIEW_TITLE):
            indices["overview"] = idx
        elif txt.startswith(SECTION_DETAIL_TITLE):
            indices["detail"] = idx
    return indices


def _section_range(
    root_children: list[dict[str, Any]],
    sec_indices: dict[str, int],
    section_key: str,
) -> tuple[int, int]:
    """Return ``(body_start, body_end)`` exclusive slice of root_children belonging to ``section_key``."""
    if section_key not in sec_indices:
        return -1, -1
    start_hdr = sec_indices[section_key]
    later = sorted(v for v in sec_indices.values() if v > start_hdr)
    end_idx = later[0] if later else len(root_children)
    return start_hdr + 1, end_idx


def _locate_item_clusters(
    root_children: list[dict[str, Any]],
    sec_indices: dict[str, int],
) -> dict[str, dict[str, Any]]:
    """Scan the three board sections and map each ``item_key`` to its root slice & blocks."""
    clusters: dict[str, dict[str, Any]] = {}
    for sec_key in (SECTION_PENDING, SECTION_IN_PROGRESS, SECTION_DONE):
        s_start, s_end = _section_range(root_children, sec_indices, sec_key)
        if s_start < 0:
            continue
        current_key: str | None = None
        current_start: int = -1
        for idx in range(s_start, s_end):
            blk = root_children[idx]
            btype = int(blk.get("block_type") or 0)
            txt = extract_block_text(blk).strip()
            m = _ITEM_HEADING_RE.search(txt) if btype in (4, 5) else None
            if m:
                if current_key is not None:
                    clusters[current_key] = {
                        "item_key": current_key,
                        "section": sec_key,
                        "start_index": current_start,
                        "end_index": idx,
                        "blocks": root_children[current_start:idx],
                    }
                current_key = m.group(1)
                current_start = idx
        if current_key is not None:
            clusters[current_key] = {
                "item_key": current_key,
                "section": sec_key,
                "start_index": current_start,
                "end_index": s_end,
                "blocks": root_children[current_start:s_end],
            }
    return clusters


def build_baseline_snapshot(
    doc_token: str,
    blocks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Capture baseline block text, checkbox done states, and highlight flags for diffing."""
    root_children, _ = _index_root_children(doc_token, blocks)
    sec_indices = _locate_sections(root_children)
    clusters = _locate_item_clusters(root_children, sec_indices)

    snap_blocks: dict[str, dict[str, Any]] = {}
    for b in blocks:
        bid = str(b.get("block_id") or "")
        if not bid:
            continue
        btype = int(b.get("block_type") or 0)
        done = None
        if btype == 17:
            done = bool(((b.get("todo") or {}).get("style") or {}).get("done", False))
        snap_blocks[bid] = {
            "block_type": btype,
            "text": extract_block_text(b),
            "done": done,
            "highlighted": bool(extract_highlighted_spans(b)),
        }

    item_sections = {k: v["section"] for k, v in clusters.items()}
    return {
        "captured_at": _now_iso(),
        "blocks": snap_blocks,
        "item_sections": item_sections,
    }


def _is_irreversible_trigger(
    *,
    item_irrev: bool,
    opt_irrev_map: dict[str, bool],
    checked_list: list[dict[str, Any]],
    has_custom_instruction: bool,
) -> bool:
    if item_irrev:
        return True
    sel = [c["option_key"] for c in checked_list if c.get("option_key")]
    if any(opt_irrev_map.get(k, False) for k in sel):
        return True
    # Free-form highlight / added-edited text / comment on an item containing
    # irreversible options MUST also trigger group strong-auth protection.
    return bool(any(opt_irrev_map.values()) and has_custom_instruction)


def _build_strong_auth_entry(
    *,
    item_key: str,
    title: str,
    section: str,
    selected_option: str,
    checked_options: list[dict[str, Any]],
    highlights: list[dict[str, Any]],
    added_or_edited: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    ambiguous: bool = False,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "item_key": item_key,
        "title": title,
        "section": section,
        "selected_option": selected_option,
        "checked_options": checked_options,
        "highlights": highlights,
        "added_or_edited": added_or_edited,
        "comments": comments,
        "irreversible": True,
        "requires_strong_auth": True,
        "human_decision_receipt_issued": False,
        "strong_auth_reason": "group_docx_lacks_block_author_identity",
        "strong_auth_action": (
            "群聊云文档无法验证复选框、批注、编辑或评论的修改人 open_id，"
            "任何分区的不可逆高危动作严禁凭云文档直接放行；"
            "请回群聊文字确认或发起 `frago app ask single-choice ... --assignee <open_id>` 强授权决策卡。"
        ),
    }
    if ambiguous:
        entry["ambiguous"] = True
        entry["reason"] = "multiple_options_checked"
    return entry


def diff_human_decisions(
    *,
    doc_token: str,
    blocks: list[dict[str, Any]],
    baseline_snapshot: dict[str, Any],
    item_meta: dict[str, dict[str, Any]],
    chat_type: str = "group",
    comments: list[dict[str, Any]] | None = None,
    subdoc_comments: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Four-modality diff extracting checkboxes, highlights, added/edited text, and comments.

    Enforces Q2=A safety guardrail: in group chats (``chat_type != 'p2p'``), checked items
    marked ``irreversible=True`` NEVER issue a ``HumanDecisionReceipt`` and are flagged
    in ``strong_auth_required_items`` for chat confirmation or ``--assignee`` decision card.
    """
    root_children, _ = _index_root_children(doc_token, blocks)
    sec_indices = _locate_sections(root_children)
    clusters = _locate_item_clusters(root_children, sec_indices)
    base_blocks = (baseline_snapshot or {}).get("blocks") or {}

    clear_decisions: list[dict[str, Any]] = []
    ambiguous_items: list[dict[str, Any]] = []
    pending_items: list[dict[str, Any]] = []
    strong_auth_required_items: list[dict[str, Any]] = []
    human_annotations: list[dict[str, Any]] = []

    is_group = str(chat_type or "group").strip().lower() != "p2p"

    # Group comments by item_key via text/quote/subdoc match
    comments_by_item: dict[str, list[dict[str, Any]]] = {}
    unmatched_comments: list[dict[str, Any]] = []
    for cm in comments or []:
        if not isinstance(cm, dict):
            continue
        quote = str(cm.get("quote") or "")
        replies_text: list[str] = []
        reply_list = ((cm.get("reply_list") or {}).get("replies")) or []
        for rep in reply_list:
            if not isinstance(rep, dict):
                continue
            elems = ((rep.get("content") or {}).get("elements")) or []
            rtxt = "".join(
                str(((e.get("text_run") or {}).get("text")) or ((e.get("text_run") or {}).get("content")) or "")
                for e in elems
                if isinstance(e, dict)
            ).strip()
            if rtxt:
                replies_text.append(rtxt)
        entry = {
            "comment_id": str(cm.get("comment_id") or ""),
            "quote": quote,
            "replies": replies_text,
            "is_solved": bool(cm.get("is_solved", False)),
            "source": "main_doc",
        }
        matched_key = ""
        m = _ITEM_HEADING_RE.search(quote)
        if m:
            matched_key = m.group(1)
        else:
            for ik in clusters:
                if ik and (ik in quote or any(ik in rt for rt in replies_text)):
                    matched_key = ik
                    break
        if matched_key:
            comments_by_item.setdefault(matched_key, []).append(entry)
        else:
            unmatched_comments.append(entry)

    for ik, sub_cms in (subdoc_comments or {}).items():
        for cm in sub_cms or []:
            if not isinstance(cm, dict):
                continue
            quote = str(cm.get("quote") or "")
            reply_list = ((cm.get("reply_list") or {}).get("replies")) or []
            replies_text = []
            for rep in reply_list:
                if not isinstance(rep, dict):
                    continue
                elems = ((rep.get("content") or {}).get("elements")) or []
                rtxt = "".join(
                    str(((e.get("text_run") or {}).get("text")) or ((e.get("text_run") or {}).get("content")) or "")
                    for e in elems
                    if isinstance(e, dict)
                ).strip()
                if rtxt:
                    replies_text.append(rtxt)
            comments_by_item.setdefault(ik, []).append(
                {
                    "comment_id": str(cm.get("comment_id") or ""),
                    "quote": quote,
                    "replies": replies_text,
                    "is_solved": bool(cm.get("is_solved", False)),
                    "source": "subdoc",
                }
            )

    for item_key, cluster in clusters.items():
        meta = item_meta.get(item_key) or {}
        item_irrev = bool(meta.get("irreversible", False))
        opt_irrev_map = {
            str(o.get("key") or ""): bool(o.get("irreversible", False))
            for o in (meta.get("options") or [])
            if isinstance(o, dict)
        }

        newly_checked: list[dict[str, Any]] = []
        newly_unchecked: list[dict[str, Any]] = []
        all_checked: list[dict[str, Any]] = []
        highlights: list[dict[str, Any]] = []
        added_or_edited: list[dict[str, Any]] = []

        for blk in cluster["blocks"]:
            bid = str(blk.get("block_id") or "")
            btype = int(blk.get("block_type") or 0)
            txt = extract_block_text(blk).strip()
            base = base_blocks.get(bid)

            # Skip machine-owned receipt blocks when scanning human edits
            is_receipt = bool(_RECEIPT_SENTINEL_RE.match(txt))

            if btype == 17:
                done_now = bool(((blk.get("todo") or {}).get("style") or {}).get("done", False))
                done_before = bool(base.get("done", False)) if isinstance(base, dict) else False
                m_opt = _OPTION_PREFIX_RE.match(txt)
                opt_key = m_opt.group(2) if m_opt else ""
                opt_rec = {"block_id": bid, "option_key": opt_key, "text": txt, "done": done_now}
                if done_now:
                    all_checked.append(opt_rec)
                if done_now and not done_before:
                    newly_checked.append(opt_rec)
                elif not done_now and done_before:
                    newly_unchecked.append(opt_rec)

            if not is_receipt:
                spans = extract_highlighted_spans(blk)
                if spans:
                    hl_entry = {
                        "item_key": item_key,
                        "block_id": bid,
                        "full_text": txt,
                        "spans": spans,
                    }
                    highlights.append(hl_entry)
                    human_annotations.append(hl_entry)

                if base is None and txt and btype not in (4, 5):
                    added_or_edited.append(
                        {"kind": "added", "block_id": bid, "block_type": btype, "text": txt}
                    )
                elif isinstance(base, dict) and txt != str(base.get("text") or "").strip():
                    added_or_edited.append(
                        {
                            "kind": "edited",
                            "block_id": bid,
                            "block_type": btype,
                            "before": str(base.get("text") or "").strip(),
                            "after": txt,
                        }
                    )

        item_comments = comments_by_item.get(item_key, [])
        has_custom_instruction = bool(highlights or added_or_edited or item_comments)
        item_title = meta.get("title") or item_key

        # Classify decision status uniformly across pending AND non-pending (in_progress/blocked/done) sections
        if cluster["section"] == SECTION_PENDING:
            effective_checked = newly_checked if newly_checked else all_checked
            selected_keys = [c["option_key"] for c in effective_checked if c.get("option_key")]
            any_opt_irrev = _is_irreversible_trigger(
                item_irrev=item_irrev,
                opt_irrev_map=opt_irrev_map,
                checked_list=effective_checked,
                has_custom_instruction=has_custom_instruction,
            )

            if len(effective_checked) > 1:
                if is_group and any_opt_irrev:
                    strong_auth_required_items.append(
                        _build_strong_auth_entry(
                            item_key=item_key,
                            title=item_title,
                            section=cluster["section"],
                            selected_option="",
                            checked_options=effective_checked,
                            highlights=highlights,
                            added_or_edited=added_or_edited,
                            comments=item_comments,
                            ambiguous=True,
                        )
                    )
                else:
                    ambiguous_items.append(
                        {
                            "item_key": item_key,
                            "section": cluster["section"],
                            "reason": "multiple_options_checked",
                            "checked_options": effective_checked,
                            "highlights": highlights,
                            "added_or_edited": added_or_edited,
                            "comments": item_comments,
                        }
                    )
            elif len(effective_checked) == 1 or has_custom_instruction:
                if is_group and any_opt_irrev:
                    strong_auth_required_items.append(
                        _build_strong_auth_entry(
                            item_key=item_key,
                            title=item_title,
                            section=cluster["section"],
                            selected_option=selected_keys[0] if selected_keys else "",
                            checked_options=effective_checked,
                            highlights=highlights,
                            added_or_edited=added_or_edited,
                            comments=item_comments,
                        )
                    )
                else:
                    clear_decisions.append(
                        {
                            "item_key": item_key,
                            "title": item_title,
                            "section": cluster["section"],
                            "selected_option": selected_keys[0] if selected_keys else "",
                            "checked_options": effective_checked,
                            "highlights": highlights,
                            "added_or_edited": added_or_edited,
                            "comments": item_comments,
                            "irreversible": any_opt_irrev,
                            "requires_strong_auth": False,
                            "human_decision_receipt_issued": False,
                        }
                    )
            else:
                pending_items.append(
                    {
                        "item_key": item_key,
                        "title": item_title,
                        "unchecked_changes": newly_unchecked,
                    }
                )
        elif newly_checked or has_custom_instruction:
            # Non-pending sections (in_progress / blocked / done): enforce the exact same
            # Q2=A group irreversible strong-auth gate for checkboxes, highlights, edits, and comments.
            selected_keys = [c["option_key"] for c in newly_checked if c.get("option_key")]
            any_opt_irrev = _is_irreversible_trigger(
                item_irrev=item_irrev,
                opt_irrev_map=opt_irrev_map,
                checked_list=newly_checked,
                has_custom_instruction=has_custom_instruction,
            )

            if is_group and any_opt_irrev:
                strong_auth_required_items.append(
                    _build_strong_auth_entry(
                        item_key=item_key,
                        title=item_title,
                        section=cluster["section"],
                        selected_option=selected_keys[0] if len(selected_keys) == 1 else "",
                        checked_options=newly_checked,
                        highlights=highlights,
                        added_or_edited=added_or_edited,
                        comments=item_comments,
                        ambiguous=len(newly_checked) > 1,
                    )
                )
            elif len(newly_checked) > 1:
                ambiguous_items.append(
                    {
                        "item_key": item_key,
                        "section": cluster["section"],
                        "reason": "multiple_options_checked",
                        "checked_options": newly_checked,
                        "highlights": highlights,
                        "added_or_edited": added_or_edited,
                        "comments": item_comments,
                    }
                )
            else:
                clear_decisions.append(
                    {
                        "item_key": item_key,
                        "title": item_title,
                        "section": cluster["section"],
                        "selected_option": selected_keys[0] if len(selected_keys) == 1 else "",
                        "checked_options": newly_checked,
                        "highlights": highlights,
                        "added_or_edited": added_or_edited,
                        "comments": item_comments,
                        "irreversible": any_opt_irrev,
                        "requires_strong_auth": False,
                        "human_decision_receipt_issued": False,
                    }
                )

    return {
        "doc_token": doc_token,
        "chat_type": chat_type,
        "total_blocks": len(blocks),
        "clear_decisions": clear_decisions,
        "ambiguous_items": ambiguous_items,
        "pending_items": pending_items,
        "strong_auth_required_items": strong_auth_required_items,
        "requires_strong_auth": bool(strong_auth_required_items),
        "human_decision_receipt_issued": False,
        "human_annotations": human_annotations,
        "unmatched_comments": unmatched_comments,
    }


class DecisionBoardEngine:
    """Orchestrates create / read_decisions / update_item / attach_subdoc on ``FeishuDocxClient``."""

    def __init__(self, client: FeishuDocxClient) -> None:
        self.client = client

    def create_decision_board(
        self,
        *,
        title: str,
        items: list[dict[str, Any]],
        chat_id: str,
        chat_type: str = "group",
        sender_open_id: str = "",
        editors: list[str] | None = None,
        folder_token: str = "",
        workspace_name: str = "Frago 工作区",
        subdir_name: str = "",
        summary_window: str = "",
        overview_columns: list[str] | None = None,
        mermaid_renderer: Callable[[str, Path], tuple[bool, str]] | None = None,
    ) -> dict[str, Any]:
        """Pre-probe permissions, create 3-section board, grant perms, return ledger + entry preview."""
        # 1. Pre-creation lightweight permission probe -> zero blank orphan docs on L3 block
        probe = self.client.probe_docx_capability(folder_token=folder_token)
        if not probe.get("ok"):
            return {
                "doc_available": False,
                "permission_blocked": True,
                "degrade_required": True,
                "degrade_level": DEGRADE_L3_ATTACHMENT,
                "fallback_format": "pdf",
                "doc_token": "",
                "doc_url": "",
                "error_code": int(probe.get("error_code") or 0),
                "missing_scopes": list(probe.get("missing_scopes") or []),
                "message": "应用未开通飞书云文档权限，未创建空文档；请按 L3 策略降级为 PDF/MD 附件 + 编号摘要交付。",
            }

        # 2. Ensure managed folder (graceful fallback to root)
        target_folder = str(folder_token or "").strip()
        if not target_folder:
            folder_res = self.client.ensure_managed_folder(
                workspace_name=workspace_name,
                subdir_name=subdir_name,
                parent_folder_token=str(probe.get("folder_token") or ""),
            )
            target_folder = str(folder_res.get("folder_token") or probe.get("folder_token") or "")

        # 3. Create main document
        try:
            doc_token, doc_url = self.client.create_document(title, folder_token=target_folder)
        except FeishuDocxError as err:
            if err.is_permission_block:
                return {
                    "doc_available": False,
                    "permission_blocked": True,
                    "degrade_required": True,
                    "degrade_level": DEGRADE_L3_ATTACHMENT,
                    "fallback_format": "pdf",
                    "doc_token": "",
                    "doc_url": "",
                    "error_code": err.code,
                    "missing_scopes": err.missing_scopes or ["docx:document"],
                    "message": "飞书云文档创建受权限拦截，请按 L3 降级为 PDF/MD 附件交付。",
                }
            raise

        # 4. Grant collaborator permissions (Q2=A: P2P full_access/edit; group default edit or --editors)
        perm_res = self.client.grant_collaborator_permissions(
            doc_token,
            chat_type=chat_type,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            editors=editors,
        )
        degrade_level = str(perm_res.get("degrade_level") or DEGRADE_L1_FULL)
        missing_scopes = list(perm_res.get("missing_scopes") or [])

        # 5. Normalize items and auto-split oversized details (>1,500 chars) into subdocs
        norm_items: list[dict[str, Any]] = []
        subdocs: dict[str, dict[str, str]] = {}
        for idx, raw_item in enumerate(items, start=1):
            it = dict(raw_item) if isinstance(raw_item, dict) else {}
            ik = str(it.get("item_key") or f"D{idx}").strip()
            it["item_key"] = ik
            st = str(it.get("state") or "pending_human").strip().lower()
            if st not in STATE_TO_SECTION:
                st = "pending_human"
            it["state"] = st
            detail_md = str(it.get("detail_markdown") or "").strip()
            if len(detail_md) > SUBDOC_AUTO_SPLIT_CHARS:
                try:
                    sub_title = f"{ik}｜{sanitize_cloud_text(str(it.get('title') or ik))} 详细说明"
                    sub_tok, sub_url = self.client.create_document(sub_title, folder_token=target_folder)
                    self.client.grant_collaborator_permissions(
                        sub_tok,
                        chat_type=chat_type,
                        chat_id=chat_id,
                        sender_open_id=sender_open_id,
                        editors=editors,
                    )
                    sub_blocks = markdown_to_docx_blocks(detail_md)
                    if sub_blocks:
                        self.client.create_children(sub_tok, sub_tok, sub_blocks)
                    subdocs[ik] = {"doc_token": sub_tok, "doc_url": sub_url, "title": sub_title}
                except FeishuDocxError:
                    pass
            norm_items.append(it)

        sec_buckets: dict[str, list[dict[str, Any]]] = {
            SECTION_PENDING: [],
            SECTION_IN_PROGRESS: [],
            SECTION_DONE: [],
        }
        for it in norm_items:
            sec_buckets[STATE_TO_SECTION[it["state"]]].append(it)
        sec_buckets[SECTION_PENDING].sort(key=lambda x: _priority_rank(str(x.get("priority") or "normal")))

        counts = {k: len(v) for k, v in sec_buckets.items()}

        # 6. Top Callout (live counts + reading guide)
        callout_text = _format_callout_summary(
            summary_window or _now_display(),
            counts,
            degrade_level=degrade_level,
        )
        callout_id, callout_text_block_id = self.client.insert_callout_block(
            doc_token,
            doc_token,
            callout_text,
            index=0,
        )

        # 7. Three live-board sections (Pending / In Progress / Done)
        body_blocks: list[dict[str, Any]] = []
        for sec_key in (SECTION_PENDING, SECTION_IN_PROGRESS, SECTION_DONE):
            body_blocks.append(
                make_heading_block(1, f"{SECTION_TITLES[sec_key]}（{counts[sec_key]} 项）")
            )
            if not sec_buckets[sec_key]:
                body_blocks.append(make_text_block("（暂无事项）"))
            else:
                for it in sec_buckets[sec_key]:
                    body_blocks.extend(
                        _build_item_cluster_blocks(it, subdoc_info=subdocs.get(it["item_key"]))
                    )
            body_blocks.append(make_divider_block())

        # Section 4 heading
        body_blocks.append(make_heading_block(1, SECTION_OVERVIEW_TITLE))
        self.client.create_children(doc_token, doc_token, body_blocks)

        # Section 4 native overview table (two-step zero-blank-line, auto-split <=9 rows)
        headers = list(overview_columns or ["编号", "事项", "状态", "摘要 / 待决点"])
        table_rows: list[list[str]] = []
        for it in norm_items:
            table_rows.append(
                [
                    it["item_key"],
                    str(it.get("title") or it["item_key"]),
                    STATE_LABELS_ZH.get(it["state"], it["state"]),
                    str(it.get("summary") or ""),
                ]
            )
        self.client.insert_native_table(doc_token, doc_token, headers, table_rows)

        # Section 5 details & Mermaid diagrams
        detail_blocks: list[dict[str, Any]] = [
            make_divider_block(),
            make_heading_block(1, SECTION_DETAIL_TITLE),
        ]
        self.client.create_children(doc_token, doc_token, detail_blocks)

        render_fn = mermaid_renderer or render_mermaid_to_png_reusing_bundled
        mermaid_embedded = 0
        for it in norm_items:
            ik = it["item_key"]
            detail_md = str(it.get("detail_markdown") or "").strip()
            mermaid_code = str(it.get("mermaid") or "").strip()
            if not detail_md and not mermaid_code:
                continue
            item_detail_blocks: list[dict[str, Any]] = [
                make_heading_block(2, f"{ik} · {it.get('title') or ik}")
            ]
            if ik in subdocs:
                item_detail_blocks.append(
                    make_subdoc_link_block(
                        subdocs[ik]["title"],
                        subdocs[ik]["doc_url"],
                        doc_token=subdocs[ik]["doc_token"],
                    )
                )
            elif detail_md:
                item_detail_blocks.extend(markdown_to_docx_blocks(detail_md))
            self.client.create_children(doc_token, doc_token, item_detail_blocks)

            if mermaid_code:
                with tempfile.TemporaryDirectory(prefix="feishu-doc-img-") as td:
                    out_png = Path(td) / f"{ik}.png"
                    ok, _reason = render_fn(mermaid_code, out_png)
                    if ok and out_png.is_file():
                        try:
                            self.client.insert_image_block(
                                doc_token,
                                doc_token,
                                out_png.read_bytes(),
                                file_name=f"{ik}_flow.png",
                            )
                            mermaid_embedded += 1
                            continue
                        except FeishuDocxError:
                            pass
                self.client.create_children(
                    doc_token,
                    doc_token,
                    [make_quote_block(f"流程图文字版（{ik}）：\n{mermaid_to_plain_summary(mermaid_code)}")],
                )

        # 8. Post-create readback to capture baseline snapshot (zero hardcoded block IDs)
        all_blocks = self.client.list_all_blocks(doc_token)
        baseline = build_baseline_snapshot(doc_token, all_blocks)
        item_meta = {
            it["item_key"]: {
                "title": str(it.get("title") or it["item_key"]),
                "state": it["state"],
                "irreversible": bool(it.get("irreversible", False)),
                "options": list(it.get("options") or []),
            }
            for it in norm_items
        }
        entry_preview = _build_entry_message_preview(
            title=title,
            doc_url=doc_url,
            degrade_level=degrade_level,
            items=norm_items,
            missing_scopes=missing_scopes,
        )

        return {
            "doc_available": True,
            "permission_blocked": False,
            "degrade_required": degrade_level != DEGRADE_L1_FULL,
            "degrade_level": degrade_level,
            "fallback_format": "chat_reply" if degrade_level == DEGRADE_L2_READONLY else "",
            "doc_token": doc_token,
            "doc_url": doc_url,
            "folder_token": target_folder,
            "title": sanitize_cloud_text(title),
            "summary_window": sanitize_cloud_text(summary_window or _now_display()),
            "callout_block_id": callout_id,
            "callout_text_block_id": callout_text_block_id,
            "permission": perm_res,
            "missing_scopes": missing_scopes,
            "counts": counts,
            "item_meta": item_meta,
            "subdocs": subdocs,
            "mermaid_embedded": mermaid_embedded,
            "baseline_snapshot": baseline,
            "entry_message_preview": entry_preview,
        }

    def read_human_decisions(
        self,
        *,
        doc_token: str,
        record: dict[str, Any],
        include_comments: bool = True,
    ) -> dict[str, Any]:
        """Full paginated readback + four-modality diff against baseline snapshot."""
        blocks = self.client.list_all_blocks(doc_token)
        comments: list[dict[str, Any]] = []
        comments_skipped_reason = ""
        subdoc_comments: dict[str, list[dict[str, Any]]] = {}
        if include_comments:
            comments, comments_skipped_reason = self.client.list_comments(doc_token)
            for ik, sinfo in (record.get("subdocs") or {}).items():
                stoken = str((sinfo or {}).get("doc_token") or "").strip()
                if stoken:
                    scms, _ = self.client.list_comments(stoken)
                    if scms:
                        subdoc_comments[ik] = scms

        result = diff_human_decisions(
            doc_token=doc_token,
            blocks=blocks,
            baseline_snapshot=record.get("baseline_snapshot") or {},
            item_meta=record.get("item_meta") or {},
            chat_type=str(record.get("chat_type") or "group"),
            comments=comments,
            subdoc_comments=subdoc_comments,
        )
        result["comments_skipped_reason"] = comments_skipped_reason
        return result

    def update_item(
        self,
        *,
        doc_token: str,
        record: dict[str, Any],
        item_key: str,
        new_state: str,
        receipt_text: str,
        max_conflict_retries: int = 3,
    ) -> dict[str, Any]:
        """Non-destructive receipt update & optimistic-lock 3-section migration.

        Guarantees:
        - NEVER clears the document; NEVER overwrites human checkboxes/highlights/additions.
        - Cross-section migration checks for composite blocks first -> safe in-place degradation.
        - Uses live ``document_revision_id`` with readback verification before deleting old range.
        - Retries up to ``max_conflict_retries`` on revision conflict.
        """
        clean_key = str(item_key or "").strip()
        clean_state = str(new_state or "").strip().lower()
        if clean_state not in STATE_TO_SECTION:
            raise ValueError(
                f"Invalid state '{new_state}'; expected one of {list(STATE_TO_SECTION)}"
            )
        target_section = STATE_TO_SECTION[clean_state]
        st_label = STATE_LABELS_ZH.get(clean_state, clean_state)
        receipt_line = (
            f"【执行回执 · {clean_key}｜{st_label} · {_now_hm()}】"
            f"{sanitize_cloud_text(receipt_text)}"
        )

        last_err: Exception | None = None
        for attempt in range(max(1, int(max_conflict_retries))):
            try:
                meta = self.client.get_document_meta(doc_token)
                rev_id = int(meta["revision_id"])
                blocks = self.client.list_all_blocks(doc_token)
                root_children, _ = _index_root_children(doc_token, blocks)
                sec_indices = _locate_sections(root_children)
                clusters = _locate_item_clusters(root_children, sec_indices)

                cluster = clusters.get(clean_key)
                if cluster is None:
                    raise KeyError(f"Item '{clean_key}' not found in document {doc_token}")

                current_section = cluster["section"]
                cluster_blocks: list[dict[str, Any]] = list(cluster["blocks"])

                # Find existing machine receipt block inside cluster (if any)
                receipt_block_id = ""
                for blk in cluster_blocks:
                    if _RECEIPT_SENTINEL_RE.match(extract_block_text(blk).strip()):
                        receipt_block_id = str(blk.get("block_id") or "")
                        break

                migrated = False
                migration_degraded = False
                degrade_reason = ""

                if target_section == current_section:
                    # Surgical in-place receipt update (zero touch to human blocks)
                    if receipt_block_id:
                        rev_id = self.client.patch_block_text(
                            doc_token,
                            receipt_block_id,
                            parse_inline_elements(receipt_line),
                            document_revision_id=rev_id,
                        )
                    else:
                        _, rev_id = self.client.create_children(
                            doc_token,
                            doc_token,
                            [make_quote_block(receipt_line)],
                            index=cluster["end_index"],
                            document_revision_id=rev_id,
                        )
                else:
                    # Check for non-copyable composite blocks (image/table/file/board...)
                    unsafe_types = [
                        int(b.get("block_type") or 0)
                        for b in cluster_blocks
                        if int(b.get("block_type") or 0) not in SAFE_COPYABLE_BLOCK_TYPES
                    ]
                    if unsafe_types:
                        migration_degraded = True
                        degrade_reason = f"composite_block_preserved_in_place:{sorted(set(unsafe_types))}"
                        if receipt_block_id:
                            rev_id = self.client.patch_block_text(
                                doc_token,
                                receipt_block_id,
                                parse_inline_elements(receipt_line),
                                document_revision_id=rev_id,
                            )
                        else:
                            _, rev_id = self.client.create_children(
                                doc_token,
                                doc_token,
                                [make_quote_block(receipt_line)],
                                index=cluster["end_index"],
                                document_revision_id=rev_id,
                            )
                    else:
                        # Optimistic-lock Deep-Copy -> Readback Verify -> Delete Old
                        cloned_blocks: list[dict[str, Any]] = []
                        replaced_receipt = False
                        for blk in cluster_blocks:
                            if str(blk.get("block_id") or "") == receipt_block_id and receipt_block_id:
                                cloned_blocks.append(make_quote_block(receipt_line))
                                replaced_receipt = True
                            else:
                                cloned_blocks.append(clone_block_for_create(blk))
                        if not replaced_receipt:
                            cloned_blocks.append(make_quote_block(receipt_line))

                        t_start, t_end = _section_range(root_children, sec_indices, target_section)
                        if t_start < 0:
                            raise RuntimeError(f"Target section '{target_section}' heading not found")

                        insert_idx = t_end
                        # Adjust old indices if inserting BEFORE old cluster
                        old_start = cluster["start_index"]
                        old_end = cluster["end_index"]
                        inserted, rev_id = self.client.create_children(
                            doc_token,
                            doc_token,
                            cloned_blocks,
                            index=insert_idx,
                            document_revision_id=rev_id,
                        )
                        inserted_ids = {
                            str(b.get("block_id") or "") for b in inserted if b.get("block_id")
                        }
                        if len(inserted_ids) < len(cloned_blocks):
                            raise RuntimeError(
                                "Migration readback abort: fewer blocks created than requested."
                            )
                        # Mandatory readback verification before deleting old range
                        verify_blocks = self.client.list_all_blocks(doc_token)
                        present_ids = {str(b.get("block_id") or "") for b in verify_blocks}
                        if not inserted_ids.issubset(present_ids):
                            raise RuntimeError(
                                "Migration readback verification failed: newly copied blocks missing."
                            )

                        shift = len(cloned_blocks) if insert_idx <= old_start else 0
                        rev_id = self.client.delete_children_range(
                            doc_token,
                            doc_token,
                            old_start + shift,
                            old_end + shift,
                            document_revision_id=rev_id,
                        )
                        migrated = True

                # Refresh item_meta & live counts on top Callout
                updated_item_meta = copy.deepcopy(record.get("item_meta") or {})
                updated_item_meta.setdefault(clean_key, {})["state"] = clean_state
                counts = {SECTION_PENDING: 0, SECTION_IN_PROGRESS: 0, SECTION_DONE: 0}
                for im in updated_item_meta.values():
                    sec = STATE_TO_SECTION.get(str((im or {}).get("state") or "pending_human"), SECTION_PENDING)
                    counts[sec] += 1

                callout_txt_id = str(record.get("callout_text_block_id") or "").strip()
                if callout_txt_id:
                    try:
                        new_callout = _format_callout_summary(
                            str(record.get("summary_window") or _now_display()),
                            counts,
                            degrade_level=str(record.get("degrade_level") or DEGRADE_L1_FULL),
                        )
                        self.client.patch_block_text(
                            doc_token,
                            callout_txt_id,
                            parse_inline_elements(new_callout),
                            document_revision_id=-1,
                        )
                    except FeishuDocxError:
                        pass

                latest_blocks = self.client.list_all_blocks(doc_token)
                new_baseline = build_baseline_snapshot(doc_token, latest_blocks)
                return {
                    "ok": True,
                    "doc_token": doc_token,
                    "item_key": clean_key,
                    "previous_section": current_section,
                    "current_section": current_section if migration_degraded else target_section,
                    "new_state": clean_state,
                    "migrated": migrated,
                    "migration_degraded": migration_degraded,
                    "degrade_reason": degrade_reason,
                    "revision_id": rev_id,
                    "counts": counts,
                    "item_meta": updated_item_meta,
                    "baseline_snapshot": new_baseline,
                    "retries_used": attempt,
                }
            except FeishuDocxError as err:
                last_err = err
                if err.is_revision_conflict and attempt + 1 < max(1, int(max_conflict_retries)):
                    self.client._sleep(min(2.0, 0.25 * (attempt + 1)))
                    continue
                raise
        raise last_err or RuntimeError("update_item exhausted retries")

    def attach_subdoc(
        self,
        *,
        doc_token: str,
        record: dict[str, Any],
        item_key: str,
        title: str,
        content_markdown: str,
    ) -> dict[str, Any]:
        """Create child subdoc in same managed folder with identical perms and link into main doc."""
        clean_key = str(item_key or "").strip()
        folder_token = str(record.get("folder_token") or "").strip()
        sub_tok, sub_url = self.client.create_document(title, folder_token=folder_token)
        perm_res = self.client.grant_collaborator_permissions(
            sub_tok,
            chat_type=str(record.get("chat_type") or "group"),
            chat_id=str(record.get("chat_id") or ""),
            sender_open_id=str(record.get("sender_open_id") or ""),
            editors=record.get("editors") or None,
        )
        blocks_to_write = markdown_to_docx_blocks(content_markdown)
        if blocks_to_write:
            self.client.create_children(sub_tok, sub_tok, blocks_to_write)

        # Insert link block at the end of target item cluster (or bottom of doc if item not found)
        all_blocks = self.client.list_all_blocks(doc_token)
        root_children, _ = _index_root_children(doc_token, all_blocks)
        sec_indices = _locate_sections(root_children)
        clusters = _locate_item_clusters(root_children, sec_indices)
        link_block = make_subdoc_link_block(title, sub_url, doc_token=sub_tok)
        target_cluster = clusters.get(clean_key)
        insert_idx = target_cluster["end_index"] if target_cluster is not None else -1
        self.client.create_children(doc_token, doc_token, [link_block], index=insert_idx)

        latest_blocks = self.client.list_all_blocks(doc_token)
        new_baseline = build_baseline_snapshot(doc_token, latest_blocks)
        updated_subdocs = copy.deepcopy(record.get("subdocs") or {})
        updated_subdocs[clean_key] = {
            "doc_token": sub_tok,
            "doc_url": sub_url,
            "title": sanitize_cloud_text(title),
        }
        return {
            "ok": True,
            "doc_token": doc_token,
            "item_key": clean_key,
            "subdoc_token": sub_tok,
            "subdoc_url": sub_url,
            "subdoc_title": sanitize_cloud_text(title),
            "permission": perm_res,
            "subdocs": updated_subdocs,
            "baseline_snapshot": new_baseline,
        }
