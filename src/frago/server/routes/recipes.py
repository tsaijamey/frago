"""Recipe API endpoints.

Provides endpoints for listing, viewing, and executing recipes.
"""

import asyncio
from typing import List

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from frago.recipes import folders
from frago.server.models import (
    RecipeItemResponse,
    RecipeDetailResponse,
    RecipeInputSchema,
    RecipeOutputSchema,
    RecipeFlowStep,
    RecipeFolderItem,
    RecipeFoldersResponse,
    RecipeFolderCreateRequest,
    RecipeFolderUpdateRequest,
    RecipeFolderAssignRequest,
    RecipeRunRequest,
    TaskItemResponse,
    CommunityRecipeItemResponse,
    CommunityRecipeInstallRequest,
    CommunityRecipeInstallResponse,
)
from frago.server.state import StateManager
from frago.server.services.recipe_service import RecipeService
from frago.server.routes.app_pages import has_page

router = APIRouter()


def _refresh_registry_for_list(last_generation: int | None = None) -> bool:
    """Atomically refresh RecipeRegistry if disk changed; return True if StateManager is stale."""
    from frago.recipes.registry import get_registry_generation, refresh_registry_if_needed

    _, rescanned = refresh_registry_if_needed()
    if rescanned:
        return True
    if last_generation is not None and last_generation >= 0:
        return get_registry_generation() != last_generation
    return False


def _build_state_recipe_responses(recipes) -> List[RecipeItemResponse]:
    """Assemble RecipeItemResponse list from StateManager snapshots off the event loop."""
    filed = folders.assignments()
    return [
        RecipeItemResponse(
            name=r.name,
            title=r.title,
            folder=filed.get(r.name),
            description=r.description,
            category=r.category,
            icon=r.icon,
            tags=r.tags,
            path=r.path,
            source=r.source,
            runtime=r.runtime,
            has_page=has_page(r.name),
        )
        for r in recipes
    ]


def _load_fallback_recipe_responses() -> List[RecipeItemResponse]:
    """Load recipes directly from RecipeService off the event loop when StateManager is uninitialized."""
    recipes = RecipeService.get_recipes()
    filed = folders.assignments()
    return [
        RecipeItemResponse(
            name=r.get("name", ""),
            title=r.get("title") or {},
            folder=filed.get(r.get("name", "")),
            description=r.get("description"),
            category=r.get("category", "atomic"),
            icon=r.get("icon"),
            tags=r.get("tags", []),
            path=r.get("path"),
            source=r.get("source"),
            runtime=r.get("runtime"),
            has_page=has_page(r.get("name", "")) if r.get("name") else False,
        )
        for r in recipes
    ]


@router.get("/recipes", response_model=List[RecipeItemResponse])
async def list_recipes() -> List[RecipeItemResponse]:
    """List all available recipes.

    Returns a list of all recipes from both atomic and workflow categories.
    Checks registry for disk changes off the event loop to pick up new recipes.
    """
    state_manager = StateManager.get_instance()

    if state_manager.is_initialized():
        # Check if recipe directories changed since last StateManager load
        try:
            last_gen = getattr(state_manager, "recipes_registry_generation", None)
            needs_refresh = await asyncio.to_thread(_refresh_registry_for_list, last_gen)
            if needs_refresh:
                await state_manager.refresh_recipes(broadcast=True)
        except Exception:
            pass

        recipes = state_manager.get_recipes()
        return await asyncio.to_thread(_build_state_recipe_responses, recipes)

    # Fallback to direct service call (off the event loop)
    return await asyncio.to_thread(_load_fallback_recipe_responses)


# ── 文件夹 ──────────────────────────────────────────────────────────────
#
# 这几条必须排在 /recipes/{name} 前面：路由按声明先后匹配，摆到后面的话 "folders"
# 会被当成一张叫 folders 的配方的名字。


def _folders_response() -> RecipeFoldersResponse:
    return RecipeFoldersResponse(
        folders=[RecipeFolderItem(**f.to_json()) for f in folders.list_folders()],
        max_folders=folders.MAX_FOLDERS,
        trouble=folders.diagnose(),
    )


def _folder_guard(fn, *args, **kwargs):
    """把文件夹那边的拒绝原样转成 400。

    话是那边写好的——「没有叫 nope 的文件夹；现有的是 market(行情研究)；要建它就
    跑这条命令」。在这里重写一遍只会让命令行和界面上看到的说法对不上。
    """
    try:
        return fn(*args, **kwargs)
    except folders.FolderError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.get("/recipes/folders", response_model=RecipeFoldersResponse)
def list_recipe_folders() -> RecipeFoldersResponse:
    """The folders on this machine, in grid order. Empty until the owner makes one."""
    return _folders_response()


@router.post("/recipes/folders", response_model=RecipeFoldersResponse)
def create_recipe_folder(request: RecipeFolderCreateRequest) -> RecipeFoldersResponse:
    """Create a folder, optionally putting recipes into it in the same move."""
    if request.recipes:
        _folder_guard(
            folders.create_with, request.id, request.recipes,
            request.name_zh, request.name_en, icon=request.icon,
        )
    else:
        _folder_guard(
            folders.add_folder, request.id,
            request.name_zh, request.name_en, icon=request.icon,
        )
    return _folders_response()


@router.patch("/recipes/folders/{folder_id}", response_model=RecipeFoldersResponse)
def update_recipe_folder(
    folder_id: str, request: RecipeFolderUpdateRequest
) -> RecipeFoldersResponse:
    """Rename a folder, change its icon, or move it along the grid."""
    if request.name_zh is not None or request.name_en is not None:
        _folder_guard(folders.rename_folder, folder_id, request.name_zh, request.name_en)
    if request.icon is not None:
        _folder_guard(folders.set_icon, folder_id, request.icon)
    if request.position is not None:
        _folder_guard(folders.move_folder, folder_id, request.position)
    return _folders_response()


@router.delete("/recipes/folders/{folder_id}", response_model=RecipeFoldersResponse)
def delete_recipe_folder(folder_id: str) -> RecipeFoldersResponse:
    """Remove a folder. The recipes inside go back to unfiled; none are deleted."""
    _folder_guard(folders.remove_folder, folder_id)
    return _folders_response()


@router.post("/recipes/folders/assign", response_model=RecipeFoldersResponse)
def assign_recipe_folder(request: RecipeFolderAssignRequest) -> RecipeFoldersResponse:
    """Move recipes into a folder, or out of whichever one they are in."""
    target = request.folder
    if target is None or target == folders.UNFILED:
        _folder_guard(folders.take, request.recipes)
    else:
        _folder_guard(folders.put, request.recipes, target)
    return _folders_response()


@router.get("/recipes/{name}", response_model=RecipeDetailResponse)
def get_recipe(name: str) -> RecipeDetailResponse:
    """Get recipe details by name.

    Args:
        name: Recipe name

    Returns:
        Recipe details including rich metadata

    Raises:
        HTTPException: 404 if recipe not found
    """
    recipe = RecipeService.get_recipe(name)

    if recipe is None:
        raise HTTPException(status_code=404, detail=f"Recipe '{name}' not found")

    # Parse inputs
    inputs = {}
    raw_inputs = recipe.get("inputs", {})
    if isinstance(raw_inputs, dict):
        for k, v in raw_inputs.items():
            if isinstance(v, dict):
                inputs[k] = RecipeInputSchema(
                    type=v.get("type", "string"),
                    required=v.get("required", False),
                    default=v.get("default"),
                    description=v.get("description"),
                )

    # Parse outputs
    outputs = {}
    raw_outputs = recipe.get("outputs", {})
    if isinstance(raw_outputs, dict):
        for k, v in raw_outputs.items():
            if isinstance(v, dict):
                outputs[k] = RecipeOutputSchema(
                    type=v.get("type", "string"),
                    description=v.get("description"),
                )

    # Parse flow (for workflows)
    flow = []
    raw_flow = recipe.get("flow", [])
    if isinstance(raw_flow, list):
        for step in raw_flow:
            if isinstance(step, dict):
                flow.append(RecipeFlowStep(
                    step=step.get("step", 0),
                    action=step.get("action", ""),
                    description=step.get("description", ""),
                    recipe=step.get("recipe"),
                    inputs=step.get("inputs", []),
                    outputs=step.get("outputs", []),
                ))

    return RecipeDetailResponse(
        name=recipe.get("name", name),
        title=recipe.get("title") or {},
        folder=folders.folder_of(recipe.get("name", name)),
        description=recipe.get("description"),
        category=recipe.get("type") or recipe.get("category") or "atomic",
        icon=recipe.get("icon"),
        tags=recipe.get("tags", []),
        path=recipe.get("path") or recipe.get("script_path"),
        source=recipe.get("source"),
        runtime=recipe.get("runtime"),
        # Rich metadata
        version=recipe.get("version"),
        base_dir=recipe.get("base_dir"),
        script_path=recipe.get("script_path"),
        metadata_path=recipe.get("metadata_path"),
        use_cases=recipe.get("use_cases", []),
        output_targets=recipe.get("output_targets", []),
        inputs=inputs,
        outputs=outputs,
        dependencies=recipe.get("dependencies", []),
        env=recipe.get("env", {}),
        source_code=recipe.get("source_code"),
        flow=flow,
        has_page=has_page(name),
    )


@router.post("/recipes/{name}/run")
async def run_recipe(name: str, request: RecipeRunRequest = None):
    """Execute a recipe synchronously.

    Args:
        name: Recipe name
        request: Optional execution parameters

    Returns:
        Recipe output (JSON parsed if valid) or task information

    Raises:
        HTTPException: 404 if recipe not found
    """
    # Verify recipe exists (off the event loop)
    recipe = await asyncio.to_thread(RecipeService.get_recipe, name)
    if recipe is None:
        raise HTTPException(status_code=404, detail=f"Recipe '{name}' not found")

    params = request.params if request else None
    timeout = request.timeout if request else 300

    # Run in thread pool to avoid blocking the event loop
    result = await asyncio.to_thread(
        RecipeService.run_recipe, name, params, timeout
    )

    if result.get("status") == "error":
        raise HTTPException(status_code=500, detail=result.get("error"))

    # Record usage for dashboard Quick Recipes
    try:
        from frago.recipes.usage_tracker import record_usage
        await asyncio.to_thread(record_usage, name)
    except Exception:
        pass

    return {
        "success": True,
        "data": result.get("data"),
        "duration_ms": result.get("duration_ms"),
        "execution_id": result.get("execution_id"),
    }


@router.post("/recipes/{name}/run-async")
def run_recipe_async(name: str, request: RecipeRunRequest = None):
    """Execute a recipe asynchronously, return execution_id immediately.

    Client polls GET /api/executions/{id} for status updates.

    Args:
        name: Recipe name
        request: Optional execution parameters

    Returns:
        execution_id, status, and poll URL

    Raises:
        HTTPException: 404 if recipe not found, 400 on validation error
    """
    recipe = RecipeService.get_recipe(name)
    if recipe is None:
        raise HTTPException(status_code=404, detail=f"Recipe '{name}' not found")

    params = request.params if request else None
    timeout = request.timeout if request else 300

    try:
        execution_id = RecipeService.run_recipe_async(name, params, timeout)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Record usage
    try:
        from frago.recipes.usage_tracker import record_usage
        record_usage(name)
    except Exception:
        pass

    return {
        "execution_id": execution_id,
        "status": "pending",
        "poll_url": f"/api/executions/{execution_id}",
    }


# ============================================================
# 在图形界面里创建配方（导演会话 + 虚拟桌面）
# ============================================================


class RecipeForgeRequest(BaseModel):
    """``POST /recipes/forge`` 的请求体。

    ``requirement`` 是人用自己的话写的需求；``page`` 是要不要界面（不要就做后端纯
    数据配方）；``name`` 可选，不给由导演定名。
    """

    requirement: str
    page: bool = True
    name: str | None = None


@router.post("/recipes/forge", status_code=201)
async def forge_recipe(request: RecipeForgeRequest) -> dict:
    """起一场「导演」会话，让人在虚拟桌面上看着配方被做出来。

    回的是导演会话的编号和一个桌面地址：页面拿地址开一扇独立窗口，桌面页在那个
    地址下会露出人类输入行，人打的字排进导演的队列（``/workbench/sessions/{sid}/send``
    带 ``wait: false``）。

    两类拒绝各有各的意思：配方名不合法或已存在 → 400；这台机器挑不了 CoreAgent → 400。
    舞台没在跑不再是拒绝的理由——导演自己 ``frago desktop up``（2026-10-08 起）。
    """
    import asyncio

    from frago.server.services import recipe_forge, workbench_agents

    try:
        launch = await asyncio.to_thread(
            recipe_forge.start,
            request.requirement,
            page=request.page,
            name=request.name,
        )
    except (recipe_forge.BadRecipeName, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except workbench_agents.AgentUnavailable as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    return {
        "session_id": launch.session_id,
        "desktop_url": launch.desktop_url,
        "recipe_name": launch.recipe_name,
    }


# ============================================================
# 配方页面开在 WebUI 里
# ============================================================


class RecipeAppShowRequest(BaseModel):
    """``POST /recipe-apps/{name}/show`` 的请求体。``slot`` 不给就是默认那一份。"""

    slot: str | None = None
    #: 可选归属会话 ID：来自某会话内代理触发的打开请求，供前端在当前会话展开留背影浮层而不切走顶层路由。
    source_session_id: str | None = None
    #: 可选目标对象定位符（如文档 ID、段落锚点等）。
    resource_id: str | None = None


#: 发出去、还在等界面回话的「打开页面」请求：请求编号 → 收到回话时置位的事件。
_pending_shows: dict[str, "asyncio.Event"] = {}

#: 等界面回话等多久。界面收到推送后立刻回，两秒足够；再久，调用方那边就是
#: 「配方跑完了、页面迟迟不出来」。
_SHOW_ACK_TIMEOUT = 2.0


@router.post("/recipe-apps/{name}/show")
async def show_recipe_app(name: str, request: RecipeAppShowRequest | None = None) -> dict:
    """让已经开着的 WebUI 在右侧打开这个配方的页面。

    配方页面过去一律开在系统浏览器的新标签里，跑十次开十个。现在先问开着的 WebUI：
    推一条 ``recipe_app_open``，收到的界面把页面 pin 到 recipes 下面并切过去，然后回
    ``/recipe-apps/ack/<编号>``。

    回 ``delivered: false`` 的情况是没有界面开着，或者开着的是还没刷新的旧界面（它
    不认这条推送，也就不会回话）。这时由调用方自己开浏览器——开的是 WebUI 的地址，
    不是裸页面，所以还是落在 WebUI 里。
    """
    import asyncio
    import secrets

    from frago.recipes.app_state import DEFAULT_SLOT, InvalidSlotName
    from frago.recipes.app_state import _validate as validate_names
    from frago.server.websocket import MessageType, create_message, get_server_boot_id, manager

    slot = (request.slot if request else None) or DEFAULT_SLOT
    source_session_id = (
        (request.source_session_id or "").strip() if request and request.source_session_id else None
    )
    resource_id = (
        (request.resource_id or "").strip() if request and request.resource_id else None
    )
    try:
        validate_names(name, slot)
    except InvalidSlotName as err:
        raise HTTPException(status_code=400, detail=str(err)) from err

    if not await asyncio.to_thread(has_page, name):
        raise HTTPException(status_code=404, detail=f"Recipe '{name}' has no page to show")

    if manager.connection_count == 0:
        return {"delivered": False}

    request_id = secrets.token_hex(8)
    event = asyncio.Event()
    _pending_shows[request_id] = event
    payload: dict[str, object] = {
        "name": name,
        "slot": slot,
        "request_id": request_id,
        "server_boot_id": get_server_boot_id(),
    }
    if source_session_id:
        payload["source_session_id"] = source_session_id
    if resource_id:
        payload["resource_id"] = resource_id
    try:
        await manager.broadcast(create_message(
            MessageType.RECIPE_APP_OPEN,
            payload,
        ))
        try:
            await asyncio.wait_for(event.wait(), timeout=_SHOW_ACK_TIMEOUT)
            delivered = True
        except TimeoutError:
            delivered = False
    finally:
        _pending_shows.pop(request_id, None)
    return {"delivered": delivered}


@router.post("/recipe-apps/ack/{request_id}")
def ack_recipe_app_show(request_id: str) -> dict:
    """界面说：那个页面我已经打开了。"""
    event = _pending_shows.get(request_id)
    if event is not None:
        event.set()
    return {"ok": event is not None}


# ============================================================
# Execution Endpoints
# ============================================================


@router.get("/executions")
def list_executions(
    recipe_name: str = None,
    limit: int = 20,
    status: str = None,
    workflow_id: str = None,
):
    """List recent execution records.

    Args:
        recipe_name: Filter by recipe name
        limit: Max results (default 20)
        status: Filter by status (pending/running/succeeded/failed/timeout/cancelled)
        workflow_id: Filter by parent workflow execution ID

    Returns:
        List of execution records
    """
    if workflow_id:
        return RecipeService.list_workflow_executions(workflow_id)
    executions = RecipeService.list_executions(
        recipe_name=recipe_name,
        limit=limit,
        status=status,
    )
    return executions


@router.post("/executions/{execution_id}/cancel")
def cancel_execution(execution_id: str):
    """Cancel a running execution.

    Args:
        execution_id: Execution ID

    Returns:
        Cancel result with status and message
    """
    result = RecipeService.cancel_execution(execution_id)
    if result["status"] == "error":
        raise HTTPException(status_code=404, detail=result["message"])
    return result


@router.get("/executions/{execution_id}")
def get_execution(execution_id: str):
    """Get a single execution by ID.

    Args:
        execution_id: Execution ID

    Returns:
        Execution record

    Raises:
        HTTPException: 404 if not found
    """
    execution = RecipeService.get_execution(execution_id)
    if execution is None:
        raise HTTPException(status_code=404, detail=f"Execution '{execution_id}' not found")
    return execution


# ============================================================
# Community Recipe Endpoints
# ============================================================


@router.get("/community-recipes", response_model=List[CommunityRecipeItemResponse])
async def list_community_recipes() -> List[CommunityRecipeItemResponse]:
    """List all community recipes with installation status.

    Returns:
        List of community recipes with installed/update status
    """
    import asyncio
    from frago.server.services.community_recipe_service import CommunityRecipeService

    service = CommunityRecipeService.get_instance()
    recipes = await service.get_recipes()

    return [
        CommunityRecipeItemResponse(
            name=r.get("name", ""),
            url=r.get("url", ""),
            description=r.get("description"),
            version=r.get("version"),
            type=r.get("type", "atomic"),
            runtime=r.get("runtime"),
            tags=r.get("tags", []),
            installed=r.get("installed", False),
            installed_version=r.get("installed_version"),
            has_update=r.get("has_update", False),
        )
        for r in recipes
    ]


@router.get(
    "/community-recipes/{name}",
    response_model=CommunityRecipeItemResponse
)
async def get_community_recipe(name: str) -> CommunityRecipeItemResponse:
    """Get specific community recipe details.

    Args:
        name: Recipe name

    Returns:
        Community recipe details

    Raises:
        HTTPException: 404 if recipe not found
    """
    from frago.server.services.community_recipe_service import CommunityRecipeService

    service = CommunityRecipeService.get_instance()
    recipes = await service.get_recipes()

    for recipe in recipes:
        if recipe.get("name") == name:
            return CommunityRecipeItemResponse(
                name=recipe.get("name", ""),
                url=recipe.get("url", ""),
                description=recipe.get("description"),
                version=recipe.get("version"),
                type=recipe.get("type", "atomic"),
                runtime=recipe.get("runtime"),
                tags=recipe.get("tags", []),
                installed=recipe.get("installed", False),
                installed_version=recipe.get("installed_version"),
                has_update=recipe.get("has_update", False),
            )

    raise HTTPException(
        status_code=404,
        detail=f"Community recipe '{name}' not found"
    )


@router.post(
    "/community-recipes/{name}/install",
    response_model=CommunityRecipeInstallResponse
)
async def install_community_recipe(
    name: str,
    request: CommunityRecipeInstallRequest = None
) -> CommunityRecipeInstallResponse:
    """Install a community recipe.

    Args:
        name: Recipe name to install
        request: Optional install options (force overwrite)

    Returns:
        Installation result
    """
    import asyncio
    from frago.server.services.community_recipe_service import CommunityRecipeService

    service = CommunityRecipeService.get_instance()
    force = request.force if request else False

    # Run in thread pool (blocking I/O)
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        lambda: service.install_recipe(name, force)
    )

    # Trigger local recipe cache refresh after install
    state_manager = StateManager.get_instance()
    await state_manager.refresh_recipes(broadcast=True)

    # Trigger community recipes refresh to update install status
    await service._do_refresh()

    return CommunityRecipeInstallResponse(
        status=result.get("status", "error"),
        recipe_name=result.get("recipe_name"),
        message=result.get("message"),
        error=result.get("error"),
    )


@router.post(
    "/community-recipes/{name}/update",
    response_model=CommunityRecipeInstallResponse
)
async def update_community_recipe(name: str) -> CommunityRecipeInstallResponse:
    """Update an installed community recipe.

    Args:
        name: Recipe name to update

    Returns:
        Update result
    """
    import asyncio
    from frago.server.services.community_recipe_service import CommunityRecipeService

    service = CommunityRecipeService.get_instance()

    # Run in thread pool (blocking I/O)
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        lambda: service.update_recipe(name)
    )

    # Trigger local recipe cache refresh after update
    state_manager = StateManager.get_instance()
    await state_manager.refresh_recipes(broadcast=True)

    # Trigger community recipes refresh to update status
    await service._do_refresh()

    return CommunityRecipeInstallResponse(
        status=result.get("status", "error"),
        recipe_name=result.get("recipe_name"),
        message=result.get("message"),
        error=result.get("error"),
    )


@router.post(
    "/community-recipes/{name}/uninstall",
    response_model=CommunityRecipeInstallResponse
)
async def uninstall_community_recipe(name: str) -> CommunityRecipeInstallResponse:
    """Uninstall an installed community recipe.

    Args:
        name: Recipe name to uninstall

    Returns:
        Uninstall result
    """
    import asyncio
    from frago.server.services.community_recipe_service import CommunityRecipeService

    service = CommunityRecipeService.get_instance()

    # Run in thread pool (blocking I/O)
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        lambda: service.uninstall_recipe(name)
    )

    # Trigger local recipe cache refresh after uninstall
    state_manager = StateManager.get_instance()
    await state_manager.refresh_recipes(broadcast=True)

    # Trigger community recipes refresh to update status
    await service._do_refresh()

    return CommunityRecipeInstallResponse(
        status=result.get("status", "error"),
        recipe_name=result.get("recipe_name"),
        message=result.get("message"),
        error=result.get("error"),
    )
