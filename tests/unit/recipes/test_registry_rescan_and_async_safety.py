"""Regression tests for RecipeRegistry mtime tracking, single-flight atomic swap,
C-accelerated YAML parsing, and non-blocking async server routes.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import yaml
from fastapi import FastAPI

from frago.recipes import metadata as metadata_mod
from frago.recipes import registry as registry_mod
from frago.recipes.exceptions import MetadataParseError
from frago.recipes.registry import (
    RecipeRegistry,
    get_fresh_registry,
    get_registry,
    get_registry_generation,
    invalidate_registry,
)
from frago.server.routes import app_pages as app_pages_routes
from frago.server.routes import app_run as app_run_routes
from frago.server.routes import bus as bus_routes
from frago.server.routes import recipes as recipes_routes
from frago.server.services.recipe_service import RecipeService
from frago.server.state import StateManager

VALID_RECIPE_MD = """---
name: {name}
title:
  zh-CN: 测试配方
  en: Test Recipe
description: Healthy test recipe
type: atomic
runtime: python
version: "1.0.0"
created_at: 2026-12-28
use_cases:
  - Regression test
output_targets:
  - stdout
inputs:
  query:
    type: string
    required: false
---

# {name}
"""

RETIRED_EXPORTS_RECIPE_MD = """---
name: {name}
description: Legacy recipe still carrying retired exports field
type: atomic
runtime: python
version: "1.0.0"
use_cases:
  - Legacy feed
output_targets:
  - stdout
exports:
  - status
---

# {name}
"""


def _write_recipe(
    root: Path,
    category: str,
    name: str,
    md_text: str,
    *,
    with_script: bool = True,
    with_page: bool = False,
) -> Path:
    recipe_dir = root / category / name
    recipe_dir.mkdir(parents=True, exist_ok=True)
    (recipe_dir / "recipe.md").write_text(md_text, encoding="utf-8")
    if with_script:
        (recipe_dir / "recipe.py").write_text(
            "# frago-recipe/1\n"
            "from frago_recipe import Recipe, export, action\n\n"
            "class Demo(Recipe):\n"
            f'    name = "{name}"\n'
            "    @export\n"
            "    def mode_info(self, params):\n"
            "        return {'ok': True}\n"
            "    @action\n"
            "    def mode_save(self, params):\n"
            "        return {'saved': True}\n",
            encoding="utf-8",
        )
    if with_page:
        assets = recipe_dir / "assets"
        assets.mkdir(exist_ok=True)
        (assets / "index.html").write_text("<h1>hello</h1>", encoding="utf-8")
    return recipe_dir


def _make_isolated_roots(tmp_path: Path) -> list[Path]:
    user_root = tmp_path / ".frago" / "recipes"
    community_root = tmp_path / ".frago" / "community-recipes"
    for root in (user_root, community_root):
        for sub in ("atomic/chrome", "atomic/system", "workflows"):
            (root / sub).mkdir(parents=True, exist_ok=True)
    return [user_root, community_root]


class TestInvalidRecipeMtimeTracking:
    """Unedited invalid recipes must not cause perpetual rescanning, while fixes hot-reload."""

    def test_invalid_retired_exports_recipe_does_not_trigger_perpetual_rescan(
        self, tmp_path: Path
    ):
        user_root, community_root = _make_isolated_roots(tmp_path)
        _write_recipe(
            user_root,
            "workflows",
            "healthy_studio",
            VALID_RECIPE_MD.format(name="healthy_studio"),
            with_page=True,
        )
        bad_dir = _write_recipe(
            community_root,
            "atomic/system",
            "cn_stock_data_feed",
            RETIRED_EXPORTS_RECIPE_MD.format(name="cn_stock_data_feed"),
        )
        bad_md = bad_dir / "recipe.md"

        with patch.object(RecipeRegistry, "_setup_search_paths"):
            reg = RecipeRegistry()
            reg.search_paths = [user_root, community_root]
            reg.scan()

        # Healthy recipe registered; invalid recipe recorded in memory only (zero sidecar files)
        assert "healthy_studio" in reg.recipes
        assert "cn_stock_data_feed" not in reg.recipes
        assert bad_md in reg.invalid_recipes
        assert "exports" in reg.invalid_recipes[bad_md]
        assert sorted(p.name for p in bad_dir.iterdir()) == ["recipe.md", "recipe.py"]

        # Crucial invariant: immediately after scan, needs_rescan() MUST be False
        assert reg.needs_rescan() is False

        # Editing the bad recipe.md to fix it must trigger hot-rediscovery
        bad_md.write_text(
            VALID_RECIPE_MD.format(name="cn_stock_data_feed"), encoding="utf-8"
        )
        bumped = bad_md.stat().st_mtime + 2.0
        os.utime(bad_md, (bumped, bumped))

        assert reg.needs_rescan() is True
        reg.scan()
        assert "cn_stock_data_feed" in reg.recipes
        assert bad_md not in reg.invalid_recipes
        assert reg.needs_rescan() is False

    def test_broken_yaml_and_missing_script_do_not_trigger_perpetual_rescan(
        self, tmp_path: Path
    ):
        user_root, _ = _make_isolated_roots(tmp_path)
        broken_dir = _write_recipe(
            user_root,
            "atomic/system",
            "broken_yaml",
            "---\nname: [unterminated\n---\n",
        )
        no_script_dir = _write_recipe(
            user_root,
            "atomic/system",
            "missing_script",
            VALID_RECIPE_MD.format(name="missing_script"),
            with_script=False,
        )

        with patch.object(RecipeRegistry, "_setup_search_paths"):
            reg = RecipeRegistry()
            reg.search_paths = [user_root]
            reg.scan()

        assert broken_dir / "recipe.md" in reg.invalid_recipes
        assert no_script_dir / "recipe.md" in reg.invalid_recipes
        assert reg.needs_rescan() is False

        # Adding the missing script updates recipe_dir mtime -> detected by needs_rescan()
        (no_script_dir / "recipe.py").write_text("# fixed", encoding="utf-8")
        bumped = no_script_dir.stat().st_mtime + 2.0
        os.utime(no_script_dir, (bumped, bumped))

        assert reg.needs_rescan() is True
        reg.scan()
        assert "missing_script" in reg.recipes
        assert no_script_dir / "recipe.md" not in reg.invalid_recipes
        assert reg.needs_rescan() is False


class TestSingleFlightAtomicSwap:
    """Concurrent refreshes must run exactly one scan and keep old snapshots readable."""

    def test_concurrent_get_fresh_registry_runs_single_scan_and_keeps_old_snapshot_readable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        user_root, _ = _make_isolated_roots(tmp_path)
        _write_recipe(
            user_root,
            "atomic/system",
            "alpha",
            VALID_RECIPE_MD.format(name="alpha"),
        )

        def _setup_isolated(self):
            self.search_paths = [user_root]

        monkeypatch.setattr(RecipeRegistry, "_setup_search_paths", _setup_isolated)
        invalidate_registry()

        initial = get_fresh_registry()
        assert "alpha" in initial.recipes
        gen_before = get_registry_generation()

        # Trigger a real disk change (new recipe)
        _write_recipe(
            user_root,
            "atomic/system",
            "beta",
            VALID_RECIPE_MD.format(name="beta"),
        )
        sub = user_root / "atomic" / "system"
        bumped = sub.stat().st_mtime + 2.0
        os.utime(sub, (bumped, bumped))
        assert initial.needs_rescan() is True

        scan_calls = 0
        scan_started = threading.Event()
        release_scan = threading.Event()
        real_scan = RecipeRegistry.scan

        def _gated_scan(self):
            nonlocal scan_calls
            scan_calls += 1
            scan_started.set()
            release_scan.wait(timeout=5.0)
            return real_scan(self)

        monkeypatch.setattr(RecipeRegistry, "scan", _gated_scan)

        results: list[RecipeRegistry] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(6)

        def _worker():
            try:
                barrier.wait(timeout=5.0)
                results.append(get_fresh_registry())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(6)]
        for t in threads:
            t.start()

        assert scan_started.wait(timeout=5.0)

        # While the scan is in flight, get_registry() MUST stay non-blocking
        # and continue returning the complete previous snapshot (never None).
        t0 = time.perf_counter()
        reader_snapshot = get_registry()
        reader_elapsed = time.perf_counter() - t0
        assert reader_snapshot is initial
        assert "alpha" in reader_snapshot.recipes
        assert reader_elapsed < 0.2

        release_scan.set()
        for t in threads:
            t.join(timeout=5.0)

        assert not errors
        assert scan_calls == 1
        assert len(results) == 6
        assert all(r is results[0] for r in results)
        assert results[0] is not initial
        assert "beta" in results[0].recipes
        assert get_registry_generation() == gen_before + 1

        # Next call sees no change -> 0 additional scans
        assert get_fresh_registry() is results[0]
        assert scan_calls == 1

    def test_no_double_scan_on_list_or_get_recipe_with_invalid_recipe_on_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        user_root, community_root = _make_isolated_roots(tmp_path)
        _write_recipe(
            user_root,
            "workflows",
            "frago_text_studio",
            VALID_RECIPE_MD.format(name="frago_text_studio"),
            with_page=True,
        )
        _write_recipe(
            community_root,
            "atomic/system",
            "cn_stock_data_feed",
            RETIRED_EXPORTS_RECIPE_MD.format(name="cn_stock_data_feed"),
        )

        def _setup_isolated(self):
            self.search_paths = [user_root, community_root]

        scan_calls = 0
        real_scan = RecipeRegistry.scan

        def _counting_scan(self):
            nonlocal scan_calls
            scan_calls += 1
            return real_scan(self)

        monkeypatch.setattr(RecipeRegistry, "_setup_search_paths", _setup_isolated)
        monkeypatch.setattr(RecipeRegistry, "scan", _counting_scan)
        invalidate_registry()

        # First call performs exactly 1 scan (NOT 2)
        detail = RecipeService.get_recipe("frago_text_studio")
        assert detail is not None
        assert detail["name"] == "frago_text_studio"
        assert scan_calls == 1

        # Subsequent calls perform 0 scans despite bad cn_stock_data_feed on disk
        for _ in range(5):
            assert RecipeService.get_recipe("frago_text_studio") is not None
            assert len(RecipeService.get_recipes()) == 1
        assert scan_calls == 1

        # Requesting a non-existent recipe must NOT destroy the singleton or trigger a rescan
        assert RecipeService.get_recipe("ppt_collab_studio") is None
        assert scan_calls == 1


class TestMetadataYamlLoader:
    """C-accelerated YAML SafeLoader should be used when available with pure-Python fallback."""

    def test_csafe_loader_preferred_and_matches_pure_python_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        if hasattr(yaml, "CSafeLoader"):
            assert metadata_mod._YAML_SAFE_LOADER is yaml.CSafeLoader
        else:
            assert metadata_mod._YAML_SAFE_LOADER is yaml.SafeLoader

        recipe_md = tmp_path / "recipe.md"
        recipe_md.write_text(
            VALID_RECIPE_MD.format(name="loader_parity"), encoding="utf-8"
        )

        parsed_default = metadata_mod.parse_metadata_file(recipe_md)

        monkeypatch.setattr(metadata_mod, "_YAML_SAFE_LOADER", yaml.SafeLoader)
        parsed_fallback = metadata_mod.parse_metadata_file(recipe_md)

        assert parsed_default == parsed_fallback
        assert parsed_default.title == {"zh-CN": "测试配方", "en": "Test Recipe"}
        assert parsed_default.created_at == "2026-12-28"

    def test_invalid_yaml_raises_metadata_parse_error_under_both_loaders(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        bad_md = tmp_path / "recipe.md"
        bad_md.write_text("---\nname: [broken\n---\n", encoding="utf-8")

        with pytest.raises(MetadataParseError):
            metadata_mod.parse_metadata_file(bad_md)

        monkeypatch.setattr(metadata_mod, "_YAML_SAFE_LOADER", yaml.SafeLoader)
        with pytest.raises(MetadataParseError):
            metadata_mod.parse_metadata_file(bad_md)


class TestAsyncRoutesDoNotBlockEventLoop:
    """Holding _registry_lock in another thread must NOT freeze the asyncio event loop."""

    @pytest.mark.asyncio
    async def test_list_and_detail_routes_stay_nonblocking_while_registry_lock_is_held(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        user_root, community_root = _make_isolated_roots(tmp_path)
        _write_recipe(
            user_root,
            "workflows",
            "frago_text_studio",
            VALID_RECIPE_MD.format(name="frago_text_studio"),
            with_page=True,
        )
        _write_recipe(
            community_root,
            "atomic/system",
            "cn_stock_data_feed",
            RETIRED_EXPORTS_RECIPE_MD.format(name="cn_stock_data_feed"),
        )

        def _setup_isolated(self):
            self.search_paths = [user_root, community_root]

        monkeypatch.setattr(RecipeRegistry, "_setup_search_paths", _setup_isolated)
        invalidate_registry()

        app = FastAPI()
        app.include_router(recipes_routes.router, prefix="/api")
        app.include_router(app_pages_routes.router, prefix="/app")
        app.include_router(app_run_routes.router, prefix="/app")
        app.include_router(bus_routes.router)

        @app.get("/api/ping")
        async def ping():
            return {"ok": True}

        # Hold _registry_lock from a background thread to simulate a slow in-flight scan
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_lock():
            with registry_mod._registry_lock:
                lock_acquired.set()
                release_lock.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_lock)
        holder.start()
        assert lock_acquired.wait(timeout=2.0)

        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8093"
            ) as client:
                # Fire routes that need the registry while _registry_lock is held
                list_task = asyncio.create_task(client.get("/api/recipes"))
                detail_task = asyncio.create_task(
                    client.get("/api/recipes/frago_text_studio")
                )
                show_task = asyncio.create_task(
                    client.post("/api/recipe-apps/frago_text_studio/show", json={})
                )
                # Give tasks a beat to reach the worker threadpool & block on _registry_lock
                await asyncio.sleep(0.05)

                # Main asyncio event loop MUST stay completely responsive!
                t0 = time.perf_counter()
                ping_resp = await client.get("/api/ping")
                ping_elapsed = time.perf_counter() - t0
                assert ping_resp.status_code == 200
                assert ping_elapsed < 0.25

                # Release the lock and verify all pending requests succeed cleanly
                release_lock.set()
                list_resp, detail_resp, show_resp = await asyncio.gather(
                    list_task, detail_task, show_task
                )
                assert list_resp.status_code == 200
                items = {item["name"]: item for item in list_resp.json()}
                assert "frago_text_studio" in items
                assert items["frago_text_studio"]["has_page"] is True
                assert "cn_stock_data_feed" not in items

                assert detail_resp.status_code == 200
                assert detail_resp.json()["name"] == "frago_text_studio"
                assert detail_resp.json()["has_page"] is True

                assert show_resp.status_code == 200
                assert show_resp.json() == {"delivered": False}
        finally:
            release_lock.set()
            holder.join(timeout=2.0)

    @pytest.mark.asyncio
    async def test_other_async_routes_do_not_block_event_loop_while_registry_lock_is_held(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """run_recipe, app_run, app_pages.serve_app_api, and bus_ask must keep event loop free."""
        user_root, _ = _make_isolated_roots(tmp_path)
        _write_recipe(
            user_root,
            "workflows",
            "frago_text_studio",
            VALID_RECIPE_MD.format(name="frago_text_studio"),
            with_page=True,
        )

        def _setup_isolated(self):
            self.search_paths = [user_root]

        monkeypatch.setattr(RecipeRegistry, "_setup_search_paths", _setup_isolated)
        monkeypatch.setattr(
            RecipeService,
            "run_recipe",
            staticmethod(
                lambda *a, **kw: {
                    "status": "ok",
                    "data": {"echo": True},
                    "error": None,
                    "duration_ms": 1,
                    "execution_id": "exec_test",
                }
            ),
        )
        invalidate_registry()

        app = FastAPI()
        app.include_router(recipes_routes.router, prefix="/api")
        app.include_router(app_pages_routes.router, prefix="/app")
        app.include_router(app_run_routes.router, prefix="/app")
        app.include_router(bus_routes.router)

        @app.get("/api/ping")
        async def ping():
            return {"ok": True}

        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_lock():
            with registry_mod._registry_lock:
                lock_acquired.set()
                release_lock.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_lock)
        holder.start()
        assert lock_acquired.wait(timeout=2.0)

        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8093"
            ) as client:
                run_task = asyncio.create_task(
                    client.post("/api/recipes/frago_text_studio/run", json={"params": {}})
                )
                app_api_task = asyncio.create_task(
                    client.get("/app/frago_text_studio/api/info")
                )
                bus_task = asyncio.create_task(
                    client.post(
                        "/api/bus/ask",
                        json={
                            "recipe": "frago_text_studio",
                            "mode": "info",
                            "params": {},
                            "caller_imports": {"frago_text_studio": ["info"]},
                        },
                        headers={"X-Frago-Recipe": "caller_demo"},
                    )
                )
                await asyncio.sleep(0.05)

                t0 = time.perf_counter()
                ping_resp = await client.get("/api/ping")
                ping_elapsed = time.perf_counter() - t0
                assert ping_resp.status_code == 200
                assert ping_elapsed < 0.25

                release_lock.set()
                run_resp, app_api_resp, bus_resp = await asyncio.gather(
                    run_task, app_api_task, bus_task
                )
                assert run_resp.status_code == 200
                assert app_api_resp.status_code == 200
                assert app_api_resp.json()["ok"] is True
                assert bus_resp.status_code == 200
                assert bus_resp.json()["ok"] is True
        finally:
            release_lock.set()
            holder.join(timeout=2.0)

    @pytest.mark.asyncio
    async def test_state_manager_catches_up_after_detail_route_triggers_rescan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """If GET /api/recipes/{new} triggers a scan first, GET /api/recipes must
        still refresh StateManager without running a second disk scan.
        """
        user_root, _ = _make_isolated_roots(tmp_path)
        _write_recipe(
            user_root,
            "atomic/system",
            "first_recipe",
            VALID_RECIPE_MD.format(name="first_recipe"),
        )

        def _setup_isolated(self):
            self.search_paths = [user_root]

        scan_calls = 0
        real_scan = RecipeRegistry.scan

        def _counting_scan(self):
            nonlocal scan_calls
            scan_calls += 1
            return real_scan(self)

        monkeypatch.setattr(RecipeRegistry, "_setup_search_paths", _setup_isolated)
        monkeypatch.setattr(RecipeRegistry, "scan", _counting_scan)
        invalidate_registry()
        StateManager.reset_instance()

        sm = StateManager.get_instance()
        # Initialize only recipe state cleanly via refresh_recipes + mark initialized
        await sm.refresh_recipes(broadcast=False)
        sm._initialized = True
        assert [r.name for r in sm.get_recipes()] == ["first_recipe"]
        assert scan_calls == 1

        # Add a second recipe on disk
        _write_recipe(
            user_root,
            "atomic/system",
            "second_recipe",
            VALID_RECIPE_MD.format(name="second_recipe"),
        )
        sub = user_root / "atomic" / "system"
        bumped = sub.stat().st_mtime + 2.0
        os.utime(sub, (bumped, bumped))

        app = FastAPI()
        app.include_router(recipes_routes.router, prefix="/api")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8093"
        ) as client:
            # Detail endpoint hits first -> scans once (scan_calls becomes 2)
            r_detail = await client.get("/api/recipes/second_recipe")
            assert r_detail.status_code == 200
            assert scan_calls == 2

            # List endpoint hits next -> notices generation moved, refreshes StateManager
            # from the already-fresh registry snapshot with ZERO extra disk scan!
            r_list = await client.get("/api/recipes")
            assert r_list.status_code == 200
            names = sorted(item["name"] for item in r_list.json())
            assert names == ["first_recipe", "second_recipe"]
            assert scan_calls == 2
