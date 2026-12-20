"""Recipe application pages, served under a stable human-readable address.

A recipe that has a UI is a small web application: its `assets/` directory is
the front end, and its state lives on the server side. This module serves that
application directly from the recipe's own directory at

    /app/<recipe-name>[/<file>]

Nothing is copied. The old scheme published a page by hashing something into a
`content_id`, copying `assets/` into `~/.frago/viewer/content/<hash>/`, dropping
a `config.json` next to it and handing out an unreadable URL. That coupled the
address to a single run, left the copies behind forever, and made "the page for
this recipe" impossible for a person to type from memory.

Four routes make up the contract:

    /app/<name>/              the recipe's index.html
    /app/<name>/config.json   synthesized per request, never a file on disk
    /app/<name>/data/<path>   read out of this requester's landing spot
    /app/<name>/<file>        any other asset, straight from assets/

One more route is the page's way back in, and it is the only one that runs a
mode: `/app/<name>/api/<mode>`, where the method decides what may be reached —
`GET`/`HEAD` only `@export` (read-only), `POST` both `@export` and `@action`.
See `serve_app_api` for why the split is where it is.

The data route names a file, never a place. Which directory that file is in is
worked out per request from who is asking (`_landing_spot`), by the same
function that tells a run where to write — so a page can be shown a recipe's own
output without any path ever crossing into the front end.

Front ends keep using relative paths (`fetch('config.json')`, `fetch('data/x.json')`),
so the page does not know it moved.

A few pages are not a recipe's at all: their front end ships inside frago (the
virtual desktop's is `frago/desktop/assets/`). They are served through the exact
same three routes under the exact same address — `_BUILT_IN` only changes where
the files are read from, and it is consulted before the recipe registry.

Running the same recipe twice does not mint a new address. A recipe that needs
to distinguish projects or sessions passes a key in the query string
(`/app/<name>?key=<id>`); without one, the default slot is served. State for
each slot lives in ~/.frago/app-state/<name>/<key>.json, written by the recipe
and read back here.

`?key=` is the owner's control and only the owner's. A visitor — anonymous or
signed in — is served the slot the access gate decided on, never one they named.
For a signed-in visitor that slot is their own account id, read from the
separate identity root; see `_slot_state`.
"""

import asyncio
import logging
import mimetypes
from importlib.resources import files
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from frago.recipes.app_state import DEFAULT_SLOT, InvalidSlotName
from frago.recipes.app_state import read as read_slot

logger = logging.getLogger(__name__)

router = APIRouter()


def _mime_type(path: Path) -> str:
    mime_type, _ = mimetypes.guess_type(str(path))
    return mime_type or "application/octet-stream"


# Let the browser keep its copy but check with us before using it. Editing a
# recipe's front end and seeing the previous version is a nasty class of bug:
# it looks exactly like "my change had no effect". The old scheme fought this
# by rewriting index.html to append a timestamp to every script tag, which each
# recipe had to reimplement. A validator on every response fixes it once, for
# everyone, and costs a 304 rather than a full transfer when nothing changed.
_REVALIDATE = {"Cache-Control": "no-cache"}

# Failures must never stick. A 404 is heuristically cacheable, so a page opened
# once before its data existed can keep failing on that device long after the
# data arrives — while the same account on a phone, fetching for the first time,
# works. That is exactly what happened: same page, same account, one device
# broken and the other fine, with nothing wrong on the server.
_NO_STORE = {"Cache-Control": "no-store"}


# Pages whose front end ships inside frago itself, keyed by the same name a
# recipe would have used. The address does not change when a page moves in here:
# `/app/agent_os` is written into the stage's instance ledger and into whatever
# browser tab is open on it, so it has to keep meaning the same page.
#
# Looked up *before* the recipe registry, deliberately. The old `agent_os_ui`
# recipe stays on disk as the rollback copy until it is retired, and a built-in
# page must never lose its address to a leftover on disk — that failure would
# show up as a stale front end with nothing anywhere reporting an error.
#
# Lazy on purpose: importing `frago.desktop` pulls in the stage's modules, and
# every other page served by this module has no reason to pay for that.
_BUILT_IN = {
    "agent_os": lambda: files("frago.desktop").joinpath("assets"),
}


def _assets_dir(name: str) -> Path:
    """Locate a page's assets directory, or explain why it can't load.

    Built-in pages (`_BUILT_IN`) answer straight from the frago package. For a
    recipe the failure modes are worth telling apart: a recipe that does not
    exist at all, one that exists but has no front end, and one that points at a
    shared front end that isn't there. All three used to surface as a blank page.

    A recipe may borrow another recipe's assets via `ui_from` in its metadata,
    for the cases where one front end genuinely serves several recipes.
    """
    if "/" in name or ".." in name:
        raise HTTPException(status_code=400, detail="Invalid recipe name")

    built_in = _BUILT_IN.get(name)
    if built_in is not None:
        # `files()` hands back a Traversable; everything downstream (FileResponse,
        # `_resolve_within`) wants a real filesystem path, and frago is installed
        # as a directory, never as a zip.
        return Path(str(built_in()))

    from frago.recipes.exceptions import RecipeNotFoundError
    from frago.recipes.registry import get_registry, invalidate_registry

    try:
        recipe = get_registry().find(name)
    except RecipeNotFoundError:
        # Not in the list the server took when it started. Every recipe created
        # after that is in this position, so its page 404s the first time
        # anybody opens it — and says the recipe does not exist, which sends
        # the reader looking for a recipe that is sitting right there on disk.
        # Look again before answering.
        try:
            invalidate_registry()
            recipe = get_registry().find(name)
        except RecipeNotFoundError as err:
            raise HTTPException(
                status_code=404, detail=f"Recipe '{name}' not found"
            ) from err

    owner = getattr(recipe.metadata, "ui_from", None) or name
    if owner != name:
        if "/" in owner or ".." in owner:
            raise HTTPException(status_code=400, detail=f"Invalid ui_from: {owner}")
        try:
            recipe = get_registry().find(owner)
        except RecipeNotFoundError as err:
            raise HTTPException(
                status_code=404,
                detail=f"Recipe '{name}' borrows its UI from '{owner}', which is not installed",
            ) from err

    base_dir = recipe.base_dir or Path(recipe.script_path).parent
    assets = base_dir / "assets"
    if not assets.is_dir():
        where = f"'{owner}'" if owner != name else f"'{name}'"
        raise HTTPException(
            status_code=404,
            detail=f"Recipe '{name}' has no assets/ directory to serve (looked in {where})",
        )
    return assets


def has_page(name: str) -> bool:
    """Whether `/app/<name>/` would serve a page rather than a 404.

    Asked by the WebUI before it offers to show a recipe's page inside itself:
    an entry that leads to "has no assets/ directory" is worse than no entry.
    """
    try:
        return (_assets_dir(name) / "index.html").is_file()
    except HTTPException:
        return False


def _resolve_within(base: Path, relative: str) -> Path:
    """Resolve `relative` under `base`, refusing anything that escapes it."""
    candidate = (base / relative).resolve()
    try:
        candidate.relative_to(base.resolve())
    except ValueError as err:
        raise HTTPException(status_code=403, detail="Access denied") from err
    return candidate


def _slot_state(name: str, request: Request) -> tuple[str, dict]:
    """Resolve the requested slot and read its state.

    A visitor does not get to name their own slot — neither anonymous nor
    signed-in. The access gate already worked out which slot this request is
    for and put it on the scope; reading `?key=` again here is what let
    `?key=public&key=private` be authorised against one slot and served from
    another.

    `?key=` stays exactly as it was for the owner (the local and token zones).
    It is how `app_state.page_url()` addresses a slot and what
    `frago recipe publish --slot` is built on; removing it there would break the
    owner switching between their own data, which was never the bug.

    A signed-in visitor's slot is their account id, and it lives under the
    separate identity root — the same string under `app-state/` would be one of
    the recipe's own slots, which is not theirs to read.

    Unless the page was exposed as one shared reading, in which case the gate
    authorised the recipe's own slot, which lives under the recipe's own root
    with no account in its path. Which root to look in is the gate's answer too
    (`serves_recipe_slot`), never something worked out here from the slot's name.
    """
    from frago.server.security import serves_recipe_slot, slot_for, zone_of

    zone = zone_of(request)
    visitor = zone in ("public", "identity")
    key = (slot_for(request) or DEFAULT_SLOT) if visitor else (
        request.query_params.get("key") or DEFAULT_SLOT
    )
    own_root = zone == "identity" and not serves_recipe_slot(request)
    try:
        return key, read_slot(name, key, identity=own_root)
    except InvalidSlotName as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/{name}")
async def serve_app_root(name: str, request: Request):
    """Redirect to the trailing-slash form so relative paths resolve correctly.

    Without the slash the browser treats the recipe name as a file and resolves
    `fetch('config.json')` against /app/, one level too high.
    """
    _assets_dir(name)  # 404 early rather than redirecting into a dead end
    query = request.url.query
    target = f"/app/{name}/" + (f"?{query}" if query else "")
    return RedirectResponse(url=target, status_code=307)


@router.get("/{name}/config.json")
async def serve_app_config(name: str, request: Request):
    """Synthesize the page's configuration for the requested slot.

    `apiBase` is relative on purpose: a hard-coded 127.0.0.1 breaks the page for
    anyone opening it from another device on the network.

    A visitor to a published page gets a different document: only the keys the
    recipe declared public, and `apiBase: null`. The API this page would
    otherwise call can run recipes and read any file on the machine, so a
    published page is a read-only rendering of what is already in `data/`. Front
    ends check `readOnly` and hide whatever would have posted.

    The question asked here is "is this the owner", not "is this anonymous". A
    signed-in visitor is neither: they are not anonymous, and they are not the
    owner. Asking the anonymous question would drop them into the else branch
    and hand them the unfiltered slot — the absolute paths of this server's
    disk, and whatever key the recipe parked in its state. Signing in changes
    *whose* data is served, never how much of it.
    """
    _assets_dir(name)
    key, state = _slot_state(name, request)

    from frago.recipes.contract import page_actions_of
    from frago.recipes.publish import public_view
    from frago.server.security import is_owner_request, serves_recipe_slot, zone_of

    owner = is_owner_request(request)
    config = dict(state) if owner else public_view(state)
    if name == "agent_os" and owner:
        try:
            from frago.desktop import stage as _desktop_stage

            config["uiVersion"] = _desktop_stage.ui_version()
        except Exception:
            pass
        try:
            from frago.init.config_manager import get_desktop_settings

            dt_cfg = get_desktop_settings()
            config["narrationMode"] = dt_cfg.narration_mode
            config["continuousListening"] = dt_cfg.continuous_listening
            config["resolution"] = dt_cfg.resolution
            config["fps"] = dt_cfg.fps
            config["operatorAgent"] = dt_cfg.operator_agent
            if "desktop" not in config and "×" in dt_cfg.resolution:
                parts = dt_cfg.resolution.split("×", 1)
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    config["desktop"] = {"w": int(parts[0]), "h": int(parts[1])}
        except Exception:
            config["narrationMode"] = "broadcast"
            config["continuousListening"] = False
            config["resolution"] = "1920×1080"
            config["fps"] = 30
            config["operatorAgent"] = None
    config["apiBase"] = "/api" if owner else None
    config["readOnly"] = not owner
    config["recipeName"] = name
    config["appBase"] = f"/app/{name}/"
    config["slot"] = key

    # Which buttons this page may show. It has to come from here rather than be
    # guessed by the front end: `readOnly` says nothing about whether the server
    # would accept a run, only whether this requester is the owner.
    #
    # The answer is now the recipe's own declaration rather than a flag on the
    # exposure entry, so a page and its run route agree by construction — both
    # read the `@action` marks off the same methods. What the exposure still
    # decides is *who is looking*, and that only subtracts: a shared reading has
    # no per-person directory for a run to write, so its readers get no actions
    # at all.
    if zone_of(request) == "identity":
        actions = () if serves_recipe_slot(request) else page_actions_of(name)
    elif owner:
        # The owner may run anything they can open, declared or not: this is
        # their machine and `/api` is already theirs. The declaration narrows a
        # page for everyone else, never for them.
        actions = page_actions_of(name)
        config["runnable"] = True
    else:
        # Anonymous visitors get neither key. What a page can be made to do is
        # not theirs to know — readOnly:true plus apiBase:null is the whole of
        # what they may infer.
        return JSONResponse(content=config, headers=_REVALIDATE)

    config["actions"] = list(actions)
    # Kept beside `actions` for the front ends written against it. It says the
    # same thing the list does, one bit shorter.
    config.setdefault("runnable", bool(actions))
    return JSONResponse(content=config, headers=_REVALIDATE)


@router.get("/{name}/api/{mode}")
@router.post("/{name}/api/{mode}")
async def serve_app_api(name: str, mode: str, request: Request):
    """A page asking its own recipe for data, or pressing one of its buttons.

    This is the other half of front-end/back-end separation. The page renders;
    when it needs numbers it calls a mode, the same way another module would —
    it never receives a path and never reads a file. A page handed an absolute
    path is the front end reaching into the back end's filesystem: the visitor
    has no such file, an endpoint able to serve it could serve any file on the
    machine, and the day the recipe's landing spot moves the page keeps reading
    the old one while every refresh reports success.

    **The method decides which of the two doors this is**, and the two doors
    admit different things:

    * ``GET`` / ``HEAD`` — read-only. Only ``@export`` modes, which are
      read-only by contract. A ``@action`` reached this way is refused with
      ``405``: the mode exists and the page may reach it, but not by asking.
      This matters because ``GET`` is not a decision the page makes — browsers
      prefetch, crawlers follow, chat clients render link previews, and none of
      them ask first. A ``@action`` reachable by ``GET`` is reachable by
      *anyone*, with no CSRF protection anywhere in the path, which is how a
      ``--public`` recipe's ``update``/``backfill`` would have been open to the
      whole internet. ``HEAD`` rides along on the same route (Starlette answers
      it from the ``GET`` handler) and gets the same answer — it used to reach
      the handler as well, so a request sent purely to fetch metadata carried
      its query string straight into a recipe execution.
    * ``POST`` — ``@export`` and ``@action`` both. An ``@action`` is a mode the
      recipe's author marked "my page may press this", and a button press is a
      POST.

    **A shared reading is read-only by construction.** ``expose --shared``
    promises that everyone on the list looks at the one copy the recipe itself
    maintains — there is no per-person directory for a write to land in, which
    is why ``/run`` refuses those readers outright. This door has to agree: a
    shared reader gets ``@export`` and nothing else. Before this it did not
    agree, and a reader could name an ``@action`` that ``config.json`` had
    already told them they had no buttons for (``actions: []``) and have it run
    against the machine's own slot.

    The door for a mode that does work on the *caller's own* data is
    ``/app/<name>/run``, and it opens only for ``@action``.
    """
    from frago.recipes.contract import exports_of, page_actions_of
    from frago.server.security import serves_recipe_slot

    method = (request.method or "").upper()
    exports = exports_of(name, mode) or ()
    actions = page_actions_of(name) or ()
    # A shared reading subtracts every button, the same way `serve_app_config`
    # subtracts them from the page. The exposure decides *who is looking*, and
    # this is that same decision applied to the other door.
    allowed_actions = () if serves_recipe_slot(request) else actions

    if method in ("GET", "HEAD"):
        if mode not in exports:
            if mode in actions:
                # The recipe declared this and the page may press it — it is
                # just not a read. Answering 403 would say "no such mode" about
                # one that plainly exists; the honest answer is that this method
                # cannot reach it.
                raise HTTPException(
                    status_code=405,
                    detail=(f"{mode} 是 {name} 标了 @action 的动作，不是只读导出。"
                            f"GET/HEAD 这扇门只收 @export 的只读 mode。"
                            f"要触发它，用 POST，或者走 POST /app/{name}/run 那扇门。"),
                    headers={"Allow": "POST"},
                )
            raise HTTPException(
                status_code=403,
                detail=(f"{name} 没有把 {mode} 开给页面读。"
                        f"它标了 @export 的是 {'、'.join(exports) or '（一个都没有）'}。"),
            )
    elif mode not in exports and mode not in allowed_actions:
        # One answer for two different failures on purpose, because from here
        # they are the same one: this recipe never opened this name to this
        # page. A shared reader naming an @action lands here rather than in a
        # branch of its own — what they may reach is exactly what they may read.
        raise HTTPException(
            status_code=403,
            detail=(f"{name} 没有把 {mode} 开给页面。"
                    f"它标了 @export 的是 {'、'.join(exports) or '（一个都没有）'}。"
                    f"标了 @action 的是 {'、'.join(actions) or '（一个都没有）'}。"),
        )

    if method in ("GET", "HEAD"):
        params = dict(request.query_params)
    else:
        try:
            params = await request.json()
        except Exception:
            params = {}
    if not isinstance(params, dict):
        params = {}

    from frago.server.services.recipe_service import RecipeService

    # Whose data this read is about.
    #
    # A signed-in visitor's page must be answered out of their own directory,
    # the same one their runs write. Until this was passed, it was not: the run
    # route built a visitor context and this one built none, so a page wrote to
    # the account's book and read back the machine's. Both said fine. Observed
    # on the server 2026-08-26 — the account's ledger sat at 46 entries while
    # every page rendered a different one of 48.
    #
    # The owner keeps `None` (their own run, their own directory), and so does
    # an anonymous visitor to a published page: they have no directory of their
    # own, and what they are meant to see is exactly what the publisher put up.
    #
    # A page exposed as one shared reading keeps `None` as well, and for the
    # same reason an anonymous reader does: everybody on its list is looking at
    # the one copy the recipe itself maintains, so the read has to be answered
    # out of that directory or it answers out of an empty one.
    ctx = None
    from frago.server.security import serves_recipe_slot, slot_for, zone_of

    if zone_of(request) == "identity" and not serves_recipe_slot(request):
        from frago.recipes import context as run_context

        identity = slot_for(request)
        if identity:
            ctx = run_context.for_visitor(name, identity)

    try:
        # Off the event loop. `run_recipe` blocks for as long as the recipe runs,
        # and an exported mode is allowed to ask another module for data — which
        # comes back to this same server on `/api/bus/ask`. Called inline, the
        # loop is blocked waiting for a recipe that is waiting for the loop, and
        # the whole server stops answering anything, health checks included.
        result = await asyncio.to_thread(
            RecipeService.run_recipe, name, params | {"mode": mode}, 300, ctx,
            show_page=False,  # the page asking is already open
        )
    except Exception as err:
        logger.warning("app api: %s/%s failed: %s", name, mode, err)
        return {"ok": False, "error": {"code": "recipe-failed", "message": str(err)}}

    if isinstance(result, dict) and result.get("status") == "error":
        # The recipe ran and said no. Passing that through as a success with an
        # empty payload is how a page ends up rendering nothing while every
        # refresh reports fine — the exact silence this contract exists to
        # remove, reintroduced one layer up.
        err = result.get("error")
        message = err.get("message") if isinstance(err, dict) else err
        return {"ok": False, "error": {"code": "recipe-failed",
                                       "message": str(message or "配方没有给出结果")}}

    data = result.get("data") if isinstance(result, dict) else result
    out = data if isinstance(data, dict) else {"result": data}

    # The same rule the base class applies to published render state, applied
    # to the other door. A page is a front end; a path in what it receives is
    # the front end reaching into the back end's filesystem — useless there,
    # and a description of the server's directory layout handed to whoever
    # opened the page.
    from frago.server.routes.bus import strip_paths

    leaked = strip_paths(out)
    if leaked:
        logger.warning("app api: %s/%s returned paths: %s", name, mode, leaked[:3])
        return {"ok": False, "error": {"code": "paths-in-export", "message":
            f"{name}/{mode} 的返回值里带了本机路径：{'；'.join(leaked[:3])}。"
            f"页面是前端，那边没有这台机器的文件系统。改成返回内容本身，"
            f"或者一个不含路径的标识。"}}
    return {"ok": True, "data": out}


def _landing_spot(name: str, request: Request) -> Path:
    """Where this requester's copy of this recipe's data lives.

    **Worked out here, never received.** The page says which file it wants, in
    the recipe's own naming; the server decides where that file is. Until this
    was so, the directory came from `dataDir` in the slot state — a path the
    recipe put there — and both halves of that were wrong. It handed a page the
    layout of the server's disk, and it broke the moment a module built on the
    base class stopped being allowed to publish a path at all: the recipe could
    no longer say, and nothing else was saying, so the owner's own page answered
    404 for every file it was written to show.

    Which copy is the same question the gate has already answered for the write
    door, asked the same way. A signed-in reader of a per-person page gets their
    own; the owner, an anonymous reader of a published page and everyone on a
    shared reading get the machine's own, because all three are looking at what
    this machine's runs produced.

    There is no branch here for "and check it did not escape somebody else's
    tree". That check existed because the directory arrived from outside and
    might be anywhere; a directory computed from the requester is inside their
    own root by construction. What still holds the line is one containment test,
    on the file address rather than the directory — see `_resolve_within`.
    """
    from frago.recipes import context
    from frago.server.security import serves_recipe_slot, slot_for, zone_of

    identity = None
    if zone_of(request) == "identity" and not serves_recipe_slot(request):
        identity = slot_for(request)
        if not identity:
            # A per-person page whose person the gate did not name. Falling
            # through to the machine's own copy is the one outcome that must
            # never happen here: it renders perfectly and it is somebody else's.
            logger.warning("app data: %s reached the per-person branch with no account", name)
            raise HTTPException(status_code=404, detail="File not found", headers=_NO_STORE)

    try:
        spot = context.data_dir_for(name, identity)
    except (context.NoIdentity, InvalidSlotName, OSError) as err:
        # Whose run this is cannot be established, so where its data lives cannot
        # be either. Answering out of any directory at all would be a guess.
        logger.warning("app data: cannot place %s: %s", name, err)
        raise HTTPException(
            status_code=404,
            detail=f"Cannot work out where '{name}' keeps its data: {err}",
            headers=_NO_STORE,
        ) from err

    if spot is None:
        # The platform is withholding this recipe's directory because its records
        # are still under an old path. Serving the new one would show an empty
        # page while everything the recipe wrote sits elsewhere.
        raise HTTPException(
            status_code=404,
            detail=(f"Recipe '{name}' has records still sitting under an old path, so the "
                    f"platform has not handed it its directory yet. Run "
                    f"`frago recipe data-migrate` and try again."),
            headers=_NO_STORE,
        )
    return spot


@router.get("/{name}/data/{file_path:path}")
async def serve_app_data(name: str, file_path: str, request: Request):
    """Serve a file out of this recipe's landing spot, without copying it.

    `file_path` is the page naming a file in the recipe's own terms — for a
    recipe that keeps several bodies of work, `projects/<project>/…`, which is
    how that layout is spelled on disk and therefore needs no second addressing
    scheme. Nothing in it is a location: the location is `_landing_spot`'s answer
    and the page never sees it.

    **The containment test is the gate, not a check.** Whatever the page asks
    for is resolved under that spot and refused if it lands anywhere else — `..`,
    an absolute path, a symlink pointing out, or any spelling that decodes to
    one, because the resolution happens after the kernel has followed every link.
    """
    _assets_dir(name)
    base = _landing_spot(name, request)

    if not base.is_dir():
        raise HTTPException(
            status_code=404,
            detail=f"'{name}' has not written anything yet: {base} does not exist",
            headers=_NO_STORE,
        )

    full_path = _resolve_within(base, file_path)
    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="File not found", headers=_NO_STORE)

    return FileResponse(path=full_path, media_type=_mime_type(full_path), headers=_REVALIDATE)


@router.get("/{name}/")
@router.get("/{name}/{file_path:path}")
async def serve_app_asset(name: str, file_path: str = ""):
    """Serve the recipe's own front-end files straight from its assets/ directory."""
    assets = _assets_dir(name)
    full_path = _resolve_within(assets, file_path or "index.html")

    if full_path.is_dir():
        full_path = full_path / "index.html"

    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(path=full_path, media_type=_mime_type(full_path), headers=_REVALIDATE)
