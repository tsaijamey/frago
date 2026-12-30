"""Recipe secrets service.

Provides read/write access to recipes.local.json,
merging recipe.md secrets schema with configured values.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any

from frago.file_guard import FileLockTimeoutError, atomic_write_text, locked_file

logger = logging.getLogger(__name__)


class RecipeSecretsService:
    """Service for recipe secrets management via recipes.local.json."""

    SECRETS_PATH = Path.home() / ".frago" / "recipes.local.json"

    @staticmethod
    def _load_secrets_file() -> dict[str, Any]:
        """Load and parse recipes.local.json."""
        path = RecipeSecretsService.SECRETS_PATH
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _save_secrets_file(data: dict[str, Any]) -> None:
        """Write data atomically to recipes.local.json under lock with 0o600 permissions."""
        path = RecipeSecretsService.SECRETS_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        with locked_file(path, timeout_s=5.0, exclusive=True):
            atomic_write_text(path, payload, encoding="utf-8")
            if os.name != "nt":
                os.chmod(path, 0o600)

    @staticmethod
    def _get_recipe_metadata(recipe_name: str) -> Any | None:
        """Get RecipeMetadata for a recipe by name."""
        from frago.recipes.registry import get_registry

        registry = get_registry()
        try:
            recipe = registry.find(recipe_name)
            return recipe.metadata if recipe is not None else None
        except Exception:
            return None

    @staticmethod
    def _resolve_ref(all_config: dict[str, Any], recipe_name: str) -> tuple[dict[str, Any], bool, str | None]:
        """Resolve $ref and return (config_data, is_ref, ref_target)."""
        raw = all_config.get(recipe_name, {})
        if "$ref" in raw:
            ref_target = raw["$ref"]
            resolved = all_config.get(ref_target, {})
            return resolved, True, ref_target
        return raw, False, None

    @staticmethod
    def _storage_key(recipe_name: str, profile: str | None = None) -> str:
        clean_profile = (profile or "").strip()
        return f"{recipe_name}:{clean_profile}" if clean_profile else recipe_name

    @staticmethod
    def _mask_identifier(key: str, raw_val: Any) -> str | None:
        """仅为非敏感标识字段（如 app_id）返回脱敏展示串；密钥字段恒返回 None。"""
        k = (key or "").lower()
        if any(s in k for s in ("secret", "token", "password", "key", "cookie")):
            return None
        val = str(raw_val or "").strip()
        if not val:
            return None
        if len(val) >= 14:
            return f"{val[:8]}****{val[-4:]}"
        if len(val) >= 6:
            return f"{val[:4]}****"
        return "****"

    @staticmethod
    def get_recipe_secrets(recipe_name: str, profile: str | None = None) -> dict[str, Any]:
        """Get secrets info for a recipe (optionally scoped to a multi-bot secret profile).

        Merges recipe.md secrets schema with configured values from recipes.local.json.
        Values are not returned (only has_value indicator, plus masked_value for non-secret IDs).
        """
        metadata = RecipeSecretsService._get_recipe_metadata(recipe_name)
        secrets_schema = metadata.secrets if metadata else {}
        storage_key = RecipeSecretsService._storage_key(recipe_name, profile)

        try:
            all_config = RecipeSecretsService._load_secrets_file()
        except (json.JSONDecodeError, OSError) as e:
            logger.error("Failed to load recipes.local.json: %s", e)
            all_config = {}

        config_data, is_ref, ref_target = RecipeSecretsService._resolve_ref(all_config, storage_key)

        fields: list[dict[str, Any]] = []
        for key, schema_def in secrets_schema.items():
            if not isinstance(schema_def, dict):
                continue
            has_val = key in config_data and config_data[key] not in (None, "")
            field_info: dict[str, Any] = {
                "key": key,
                "type": schema_def.get("type", "string"),
                "required": schema_def.get("required", False),
                "description": schema_def.get("description", ""),
                "has_value": has_val,
                "masked_value": RecipeSecretsService._mask_identifier(key, config_data.get(key)) if has_val else None,
            }
            if "default" in schema_def:
                field_info["default"] = schema_def["default"]
            fields.append(field_info)

        return {
            "recipe_name": storage_key,
            "fields": fields,
            "is_ref": is_ref,
            "ref_target": ref_target,
        }

    @staticmethod
    def update_recipe_secrets(
        recipe_name: str, updates: dict[str, Any], profile: str | None = None
    ) -> dict[str, Any]:
        """Update secrets for a recipe (or a profiled slot) in recipes.local.json."""
        path = RecipeSecretsService.SECRETS_PATH
        try:
            with locked_file(path, timeout_s=5.0, exclusive=True):
                try:
                    all_config = RecipeSecretsService._load_secrets_file()
                except (json.JSONDecodeError, OSError) as e:
                    logger.error("Failed to load recipes.local.json: %s", e)
                    return {"status": "error", "error": f"Failed to load recipes.local.json: {e}"}

                storage_key = RecipeSecretsService._storage_key(recipe_name, profile)
                # Explicit $ref management (e.g. feishu_console linking doc recipes to feishu_send_message)
                if set(updates.keys()) == {"$ref"}:
                    ref_val = updates.get("$ref")
                    if ref_val is None or str(ref_val).strip() == "":
                        all_config.pop(storage_key, None)
                    else:
                        all_config[storage_key] = {"$ref": str(ref_val).strip()}
                else:
                    # Resolve $ref — write to the target
                    write_key = storage_key
                    raw = all_config.get(write_key, {})
                    if isinstance(raw, dict) and "$ref" in raw:
                        write_key = raw["$ref"]

                    current = all_config.get(write_key, {})
                    # Don't overwrite $ref entries in the target
                    if not isinstance(current, dict) or "$ref" in current:
                        current = {}

                    for k, v in updates.items():
                        if v is None:
                            current.pop(k, None)
                        else:
                            current[k] = v

                    all_config[write_key] = current

                try:
                    RecipeSecretsService._save_secrets_file(all_config)
                except OSError as e:
                    logger.error("Failed to save recipes.local.json: %s", e)
                    return {"status": "error", "error": f"Failed to save recipes.local.json: {e}"}
        except (FileLockTimeoutError, OSError) as e:
            logger.error("Failed to lock recipes.local.json: %s", e)
            return {"status": "error", "error": f"Failed to save recipes.local.json: {e}"}

        return {"status": "ok"}

    @staticmethod
    def delete_recipe_secrets(recipe_name: str, profile: str) -> dict[str, Any]:
        """Delete a profiled secret slot ``<recipe_name>:<profile>`` from recipes.local.json."""
        clean_profile = (profile or "").strip()
        if not clean_profile:
            return {"status": "error", "error": "profile is required for deleting secret slots"}
        path = RecipeSecretsService.SECRETS_PATH
        try:
            with locked_file(path, timeout_s=5.0, exclusive=True):
                try:
                    all_config = RecipeSecretsService._load_secrets_file()
                except (json.JSONDecodeError, OSError) as e:
                    logger.error("Failed to load recipes.local.json: %s", e)
                    return {"status": "error", "error": f"Failed to load recipes.local.json: {e}"}

                target_key = RecipeSecretsService._storage_key(recipe_name, clean_profile)
                removed = target_key in all_config
                if removed:
                    all_config.pop(target_key, None)
                    try:
                        RecipeSecretsService._save_secrets_file(all_config)
                    except OSError as e:
                        logger.error("Failed to save recipes.local.json: %s", e)
                        return {"status": "error", "error": f"Failed to save recipes.local.json: {e}"}
        except (FileLockTimeoutError, OSError) as e:
            logger.error("Failed to lock recipes.local.json: %s", e)
            return {"status": "error", "error": f"Failed to save recipes.local.json: {e}"}

        return {"status": "ok", "removed": removed}
