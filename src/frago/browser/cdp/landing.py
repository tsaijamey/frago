"""The CDP browser's landing page: one address, one predicate.

`frago browser -b cdp start` opens a dashboard tab and every cleanup path in
the codebase must recognise it, or the next sweep closes the very tab the
launcher just opened.

Both facts used to be copy-pasted: two modules each defined their own
``LANDING_PAGE_URL``, and eight places hand-wrote
``"/chrome/dashboard" in url or title == "frago"``. When the command group was
renamed ``chrome`` -> ``browser`` (2026-08), the server route moved to
``/browser/dashboard`` and none of those ten copies followed.

Nothing broke loudly, which is why it survived: the web UI answers every
unknown path with its own shell at HTTP 200, so the stale address kept
returning a page titled ``frago``. The tab looked right and its state poll
silently received HTML instead of JSON, so the dashboard simply never updated.
Discovered 2026-08-10 by comparing byte counts — ``/``,
``/chrome/dashboard``, ``/chrome/dashboard/state`` and a deliberately bogus
path all returned exactly 5198 bytes.

So: one address here, one predicate here, and the predicate keeps answering
true for the old path — a browser started before this fix is still running,
and its landing tab must not be mistaken for an orphan and closed.
"""

from frago.server.port import resolve_server_port

LANDING_PAGE_PATH = "/browser/dashboard"


def landing_page_server_port() -> int:
    """Resolve the active Frago server port dynamically."""
    return resolve_server_port()


def landing_page_url() -> str:
    """Build the landing page URL against the active server port."""
    return f"http://127.0.0.1:{landing_page_server_port()}{LANDING_PAGE_PATH}"


# Module-level defaults (resolved at import time; prefer landing_page_url() at runtime).
LANDING_PAGE_SERVER_PORT = landing_page_server_port()
LANDING_PAGE_URL = landing_page_url()

# Pre-rename address. Recognised, never opened.
LEGACY_LANDING_PAGE_PATHS = ("/chrome/dashboard",)

# The landing page sets this title. Kept as a second signal because the tab is
# also identified before its URL settles.
LANDING_PAGE_TITLE = "frago"


def is_landing_page(url: str | None, title: str | None = None) -> bool:
    """Is this tab the CDP browser's own landing page?

    Callers use it to decide "leave this tab alone". Deliberately generous:
    mistaking the landing page for an orphan closes a tab frago itself opened,
    while the opposite error only leaves one extra tab open.
    """
    url = url or ""
    if LANDING_PAGE_PATH in url:
        return True
    if any(path in url for path in LEGACY_LANDING_PAGE_PATHS):
        return True
    return (title or "") == LANDING_PAGE_TITLE
