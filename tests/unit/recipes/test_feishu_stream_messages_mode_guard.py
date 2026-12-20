"""Tests for #171: FeishuStreamMessages query-parameter guard against accidental stream mode."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_RUNTIME_DIR = _ROOT / "src" / "frago" / "recipes" / "runtime"
_RECIPE_PATH = (
    _ROOT
    / "src"
    / "frago"
    / "resources"
    / "recipes"
    / "atomic"
    / "system"
    / "feishu_stream_messages"
    / "recipe.py"
)


def _load_feishu_module():
    """Load bundled recipe.py without writing __pycache__ or invoking Recipe.main()."""
    runtime_str = str(_RUNTIME_DIR)
    added = False
    if runtime_str not in sys.path:
        sys.path.insert(0, runtime_str)
        added = True
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        import frago_recipe

        mod = types.ModuleType("feishu_stream_messages_test_mod")
        mod.__file__ = str(_RECIPE_PATH)
        code = compile(_RECIPE_PATH.read_text(encoding="utf-8"), str(_RECIPE_PATH), "exec")
        with patch.object(frago_recipe.Recipe, "main", classmethod(lambda cls, argv=None: None)):
            exec(code, mod.__dict__)  # noqa: S102
        return mod
    finally:
        sys.dont_write_bytecode = prev_dont_write
        if added and runtime_str in sys.path:
            sys.path.remove(runtime_str)


@pytest.mark.parametrize(
    ("param_key", "param_value"),
    [
        ("chat_id", "oc_demo_group"),
        ("days", 7),
        ("max_pages_per_chat", 1),
        ("page_size", 20),
        ("save_snapshot", False),
        ("limit", 10),
        ("sort_type", "ByCreateTimeDesc"),
        ("max_pages", 2),
    ],
)
def test_implicit_stream_rejects_query_params_before_connecting(param_key, param_value):
    mod = _load_feishu_module()
    recipe = mod.FeishuStreamMessages(params={param_key: param_value})
    recipe._load_credentials = MagicMock(
        side_effect=AssertionError("should fail before loading credentials")
    )

    with pytest.raises(mod.RecipeFailed) as exc_info:
        recipe.mode_stream()

    msg = str(exc_info.value)
    assert param_key in msg
    assert '"mode": "read_group_messages"' in msg
    recipe._load_credentials.assert_not_called()


def test_stream_without_query_params_proceeds_for_backward_compat(tmp_path, monkeypatch):
    monkeypatch.setenv("FRAGO_RECIPE_DATA_DIR", str(tmp_path))
    mod = _load_feishu_module()
    recipe = mod.FeishuStreamMessages(params={"notify_recipe": "feishu_send_message"})

    class _SentinelStop(Exception):
        pass

    recipe._load_credentials = MagicMock(side_effect=_SentinelStop("reached credentials"))

    with pytest.raises(_SentinelStop):
        recipe.mode_stream()

    recipe._load_credentials.assert_called_once()


def test_stream_with_no_params_still_allowed(tmp_path, monkeypatch):
    monkeypatch.setenv("FRAGO_RECIPE_DATA_DIR", str(tmp_path))
    mod = _load_feishu_module()
    recipe = mod.FeishuStreamMessages(params={})

    class _SentinelStop(Exception):
        pass

    recipe._load_credentials = MagicMock(side_effect=_SentinelStop("reached credentials"))

    with pytest.raises(_SentinelStop):
        recipe.mode_stream()

    recipe._load_credentials.assert_called_once()
