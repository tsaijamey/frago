"""Unit tests for IngestionScheduler multi-instance secret_profile propagation (#153)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from frago.server.services.ingestion.scheduler import ChannelConfig, IngestionScheduler


def _load_feishu_stream_module():
    """Load bundled feishu_stream_messages recipe with standalone runtime on sys.path."""
    import sys

    runtime_dir = str(
        Path(__file__).resolve().parents[5] / "src/frago/recipes/runtime"
    )
    recipe_path = (
        Path(__file__).resolve().parents[5]
        / "src/frago/resources/recipes/atomic/system/feishu_stream_messages/recipe.py"
    )
    added = runtime_dir not in sys.path
    if added:
        sys.path.insert(0, runtime_dir)
    try:
        import frago_recipe

        spec = importlib.util.spec_from_file_location("feishu_stream_test_mod", recipe_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        with patch.object(frago_recipe.Recipe, "main", classmethod(lambda cls, argv=None: None)):
            spec.loader.exec_module(mod)
        return mod
    finally:
        if added and runtime_dir in sys.path:
            sys.path.remove(runtime_dir)


class TestIngestionSchedulerSecretProfile:
    @pytest.mark.asyncio
    async def test_stream_loop_propagates_secret_profile_into_params_for_multi_instance(self):
        default_ch = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile=None,
        )
        bot_b_ch = ChannelConfig(
            name="feishu:bot_b",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="  bot_b  ",
        )
        scheduler = IngestionScheduler([default_ch, bot_b_ch])
        captured_specs = []

        class _FakeSupervisor:
            def __init__(self, spec, sink, *, runner=None, stop_event=None):
                captured_specs.append(spec)

            async def run(self):
                return None

        with patch(
            "frago.server.services.recipe_supervisor.RecipeSupervisor",
            _FakeSupervisor,
        ):
            await scheduler._stream_loop(default_ch)
            await scheduler._stream_loop(bot_b_ch)

        assert len(captured_specs) == 2

        default_spec, bot_b_spec = captured_specs
        assert default_spec.params == {"notify_recipe": "feishu_send_message"}
        assert default_spec.secret_profile is None

        assert bot_b_spec.params == {
            "notify_recipe": "feishu_send_message",
            "secret_profile": "bot_b",
        }
        assert bot_b_spec.secret_profile == "bot_b"

    @pytest.mark.asyncio
    async def test_poll_channel_propagates_secret_profile_into_params(self):
        default_ch = ChannelConfig(
            name="mail_default",
            poll_recipe="mail_poll",
            notify_recipe="mail_send",
            mode="poll",
            secret_profile="   ",
        )
        work_ch = ChannelConfig(
            name="mail_work",
            poll_recipe="mail_poll",
            notify_recipe="mail_send",
            mode="poll",
            secret_profile=" work_bot ",
        )
        scheduler = IngestionScheduler([default_ch, work_ch])
        fake_runner = MagicMock()
        fake_runner.run.return_value = {"success": True, "data": {"messages": []}}
        scheduler._runner = fake_runner

        await scheduler._poll_channel(default_ch)
        await scheduler._poll_channel(work_ch)

        assert fake_runner.run.call_count == 2
        first_args, first_kwargs = fake_runner.run.call_args_list[0]
        assert first_args == ("mail_poll",)
        assert first_kwargs == {
            "params": {"notify_recipe": "mail_send"},
            "secret_profile": None,
        }

        second_args, second_kwargs = fake_runner.run.call_args_list[1]
        assert second_args == ("mail_poll",)
        assert second_kwargs == {
            "params": {"notify_recipe": "mail_send", "secret_profile": "work_bot"},
            "secret_profile": "work_bot",
        }

    @pytest.mark.asyncio
    async def test_stream_specs_isolate_feishu_directory_filenames(self):
        """Two stream channel instances with different profiles resolve distinct directory files."""
        ch_a = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile=None,
        )
        ch_b = ChannelConfig(
            name="feishu:bot_b",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="bot_b",
        )
        params_a, _ = IngestionScheduler._channel_recipe_params(ch_a)
        params_b, _ = IngestionScheduler._channel_recipe_params(ch_b)

        mod = _load_feishu_stream_module()
        recipe_cls = mod.FeishuStreamMessages
        inst_a = recipe_cls(params_a)
        inst_b = recipe_cls(params_b)

        fname_a = inst_a._directory_filename()
        fname_b = inst_b._directory_filename()
        assert fname_a == "directory.json"
        assert fname_b == "directory.bot_b.json"
        assert fname_a != fname_b
