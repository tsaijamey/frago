"""Recipe management service.

Provides functionality for listing, viewing, and executing recipes.
"""

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class RecipeService:
    """Service for recipe management operations.

    Note: This service always loads fresh from storage.
    For cached access, use StateManager.get_recipes().
    """

    @classmethod
    def get_recipes(cls, force_reload: bool = False) -> list[dict[str, Any]]:  # noqa: ARG003 — kept for API compatibility
        """Get list of available recipes.

        Args:
            force_reload: Ignored. Always loads fresh. Use StateManager for caching.

        Returns:
            List of recipe dictionaries.
        """
        return cls._load_recipes()

    @classmethod
    def _load_recipes(cls) -> list[dict[str, Any]]:
        """Load recipes directly from RecipeRegistry.

        Uses Python module directly instead of CLI to avoid cmd.exe flash on Windows.
        Uses singleton registry with mtime-based cache invalidation.

        Returns:
            List of recipe dictionaries.
        """
        recipes = []
        try:
            from frago.recipes.registry import get_registry, invalidate_registry

            registry = get_registry()
            # Check if registry needs refresh due to file changes
            if registry.needs_rescan():
                invalidate_registry()
                registry = get_registry()

            for recipe in registry.list_all():
                recipes.append({
                    "name": recipe.metadata.name,
                    # 原样传，不在这里挑语言：界面在本地切中英，不会为换一门语言
                    # 回来要一次数据。回落到 name 由客户端按同一套规则做。
                    "title": dict(recipe.metadata.title),
                    "description": recipe.metadata.description,
                    "category": recipe.metadata.type,
                    "tags": recipe.metadata.tags or [],
                    "path": str(recipe.script_path) if recipe.script_path else None,
                    "source": recipe.source,
                    "runtime": recipe.metadata.runtime,
                })
        except Exception as e:
            logger.warning("Failed to load recipes from registry: %s", e)

        # Fallback to filesystem if no recipes loaded
        if not recipes:
            recipes = cls._load_recipes_from_filesystem()

        return recipes

    @staticmethod
    def _load_recipes_from_filesystem() -> list[dict[str, Any]]:
        """Load recipes from filesystem as fallback.

        Returns:
            List of recipe dictionaries.
        """
        recipes = []
        recipe_dirs = [
            Path.home() / ".frago" / "recipes",
        ]

        for recipe_dir in recipe_dirs:
            if not recipe_dir.exists():
                continue

            for path in recipe_dir.rglob("*.js"):
                recipes.append({
                    "name": path.stem,
                    "description": None,
                    "category": "atomic" if "atomic" in str(path) else "workflow",
                    "tags": [],
                    "path": str(path),
                })

            for path in recipe_dir.rglob("*.py"):
                if path.stem != "__init__":
                    recipes.append({
                        "name": path.stem,
                        "description": None,
                        "category": "atomic" if "atomic" in str(path) else "workflow",
                        "tags": [],
                        "path": str(path),
                    })

        return recipes

    @classmethod
    def get_recipe(cls, name: str) -> dict[str, Any] | None:
        """Get recipe details by name.

        Args:
            name: Recipe name.

        Returns:
            Recipe dictionary or None if not found.
        """
        try:
            from frago.recipes.registry import get_registry, invalidate_registry

            registry = get_registry()
            if registry.needs_rescan():
                invalidate_registry()
                registry = get_registry()
            recipe = registry.find(name)

            m = recipe.metadata
            data = {
                "name": m.name,
                "title": dict(m.title),
                "type": m.type,
                "runtime": m.runtime,
                "version": m.version,
                "created_at": m.created_at,
                "updated_at": m.updated_at,
                "source": recipe.source,
                "base_dir": str(recipe.base_dir) if recipe.base_dir else None,
                "script_path": str(recipe.script_path),
                "metadata_path": str(recipe.metadata_path),
                "description": m.description,
                "use_cases": m.use_cases,
                "tags": m.tags,
                "output_targets": m.output_targets,
                "inputs": m.inputs,
                "outputs": m.outputs,
                "dependencies": m.dependencies,
                "secrets": m.secrets,
                "flow": m.flow,
            }

            # Read source code if script_path exists
            if recipe.script_path:
                try:
                    data["source_code"] = Path(recipe.script_path).read_text(encoding="utf-8")
                except Exception as e:
                    logger.warning("Failed to read recipe source code: %s", e)
                    data["source_code"] = None

            return data
        except Exception as e:
            logger.warning("Failed to get recipe from registry: %s", e)

        # Fallback to list lookup
        recipes = cls.get_recipes()
        for recipe in recipes:
            if recipe.get("name") == name:
                return recipe

        return None

    @staticmethod
    def run_recipe(
        name: str,
        params: dict[str, Any] | None = None,
        timeout: int | None = None,
        ctx: Any = None,
        show_page: bool = True,
    ) -> dict[str, Any]:
        """Execute a recipe synchronously.

        This is a blocking method. Callers in async context
        MUST use asyncio.to_thread() to avoid blocking the event loop.

        Args:
            name: Recipe name.
            params: Optional parameters.
            timeout: Timeout in seconds. None means no limit, which is what
                the runner already does with a timeout it was not given.
                Accepted and then dropped until 2026-09-22 — a caller asking
                for two hours and a caller asking for five minutes got the
                same thing: a recipe nobody was timing.
            ctx: Whose run this is. ``None`` means the owner — which is right
                for a run nobody signed in for, and wrong for every other kind.
                Leaving it out was how a signed-in person's page read came back
                out of the machine's directory instead of their own.
            show_page: False when the run came from the recipe's own page, so
                an ``open_url`` in its result does not open that page again.

        Returns:
            Result dictionary with status, data, and optionally error.
        """
        import time

        start_time = time.time()

        try:
            from frago.recipes.runner import RecipeRunner

            call_params = dict(params or {})
            secret_profile = str(call_params.get("secret_profile") or "").strip() or None
            runner = RecipeRunner()
            result = runner.run(
                name,
                call_params,
                timeout=timeout,
                ctx=ctx,
                show_page=show_page,
                secret_profile=secret_profile,
            )

            duration_ms = int((time.time() - start_time) * 1000)

            return {
                "status": "ok" if result.get("success") else "error",
                "data": result.get("data"),
                "error": result.get("error"),
                "duration_ms": duration_ms,
                "execution_id": result.get("execution_id"),
            }

        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000)
            from frago.recipes.exceptions import RecipeExecutionError
            # Prefer the recipe's own reported reason so the user-facing message
            # is a single clean line (e.g. "缺少必填参数：…") instead of the
            # English exit-code boilerplate mixed with a localized reason.
            detail = getattr(e, "detail", "") if isinstance(e, RecipeExecutionError) else ""
            error_msg = detail or str(e)
            if "TimeoutExpired" in error_msg or "timed out" in error_msg.lower():
                error_msg = "Execution timed out"
            logger.error("Recipe execution failed: %s", e)
            return {
                "status": "error",
                "data": None,
                "error": error_msg,
                "duration_ms": duration_ms,
            }

    @staticmethod
    def run_recipe_async(
        name: str,
        params: dict[str, Any] | None = None,
        timeout: int = 300,
    ) -> str:
        """Execute a recipe asynchronously, return execution_id.

        Validates parameters synchronously, then submits to background thread pool.

        Args:
            name: Recipe name.
            params: Optional parameters.
            timeout: Timeout in seconds (default 300).

        Returns:
            execution_id for polling via GET /api/executions/{id}.
        """
        from frago.recipes.runner import RecipeRunner

        runner = RecipeRunner()
        return runner.run_async(name, params, timeout=timeout)

    @staticmethod
    def get_execution(execution_id: str) -> dict[str, Any] | None:
        """Get a single execution by ID."""
        from frago.recipes.execution_store import ExecutionStore

        store = ExecutionStore()
        execution = store.get(execution_id)
        if execution:
            return execution.to_dict()
        return None

    @staticmethod
    def cancel_execution(execution_id: str) -> dict[str, Any]:
        """Cancel a running execution.

        Returns:
            Dict with status and message.
        """
        from frago.recipes.runner import RecipeRunner

        runner = RecipeRunner()
        cancelled = runner.cancel(execution_id)
        if cancelled:
            return {"status": "ok", "message": f"Execution {execution_id} cancelled"}
        return {"status": "error", "message": f"Execution {execution_id} not found or already finished"}

    @staticmethod
    def list_workflow_executions(workflow_id: str) -> list[dict[str, Any]]:
        """List all executions belonging to a workflow."""
        from frago.recipes.execution_store import ExecutionStore

        store = ExecutionStore()
        executions = store.list_by_workflow(workflow_id)
        return [e.to_dict() for e in executions]

    @staticmethod
    def list_executions(
        recipe_name: str | None = None,
        limit: int = 20,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recent executions."""
        from frago.recipes.execution import ExecutionStatus
        from frago.recipes.execution_store import ExecutionStore

        store = ExecutionStore()
        status_filter = ExecutionStatus(status) if status else None
        executions = store.list_recent(
            recipe_name=recipe_name,
            limit=limit,
            status=status_filter,
        )
        return [e.to_dict() for e in executions]
