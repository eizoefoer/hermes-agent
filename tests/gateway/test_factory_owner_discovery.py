"""Exercise the ordinary owner plugin through native Telegram callbacks."""

import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import factory_owner_preview as plugin


COMMAND = "/factory_preview"
DESTINATION = "https://fixture.invalid/reviewed-preview"


@pytest.fixture
def owner_discovery(monkeypatch, tmp_path):
    import telegram

    from gateway import pairing
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.hooks import HookRegistry
    from gateway.platforms.telegram import TelegramAdapter
    from gateway.run import GatewayRunner
    from gateway.session import SessionStore
    from hermes_cli import plugins

    home = tmp_path / ".hermes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42,43")
    monkeypatch.delenv("HERMES_ENABLE_PROJECT_PLUGINS", raising=False)
    plugin_dir = home / "plugins" / "factory-owner-preview"
    plugin_dir.mkdir(parents=True)
    (home / "config.yaml").write_text("plugins:\n  enabled: [factory-owner-preview]\n", encoding="utf-8")
    manifest = Path(plugin.__file__).with_suffix(".yaml")
    (plugin_dir / "plugin.yaml").write_bytes(manifest.read_bytes())
    (plugin_dir / "__init__.py").write_text(
        "from gateway.factory_owner_preview import register\n", encoding="utf-8",
    )
    monkeypatch.setattr(plugin, "_read_result", lambda: (42, 56, DESTINATION))
    reserve = AsyncMock(return_value="accepted")
    save_feedback = Mock(return_value=True)
    monkeypatch.setattr(plugin, "_request_build", reserve)
    monkeypatch.setattr(plugin, "_feedback_draft", save_feedback)
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, "_plugin_manager", manager)
    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", lambda: tmp_path / "no-bundled-plugins")
    monkeypatch.setattr(manager, "_scan_entry_points", lambda: [])
    manager.discover_and_load()
    assert plugins.get_factory_owner_handler() is not None

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)

    async def confirm_reply(**kwargs):
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=99,
                  has_protected_content=kwargs["protect_content"])

    platform_config = PlatformConfig(enabled=True)
    adapter = TelegramAdapter(platform_config)
    bot = NS(id=56, username="fixture_bot", _LOGGER=NS(isEnabledFor=lambda level: False),
             send_message=AsyncMock(side_effect=confirm_reply))
    adapter._bot = bot
    adapter._app = NS(bot=bot)
    context = NS(application=adapter._app, bot=bot)

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: platform_config}, unauthorized_dm_behavior="ignore")
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = SessionStore(home / "sessions", runner.config)
    monkeypatch.setattr(pairing, "PAIRING_DIR", home / "pairing")
    runner.pairing_store = pairing.PairingStore()
    runner.hooks = HookRegistry()
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._handle_message_with_agent = AsyncMock(side_effect=AssertionError("unexpected agent turn"))
    command_hook = Mock(return_value=None)
    runner.hooks._handlers["command:factory_preview"] = [command_hook]
    monkeypatch.setattr(adapter, "handle_message", runner._handle_message)
    monkeypatch.setattr(adapter, "_text_batch_delay_seconds", 0)

    def update(text, number, *, command=True, sender=42, raw_bot=bot):
        entities = [NS(type="bot_command", offset=0, length=len(COMMAND))] if command else []
        message = NS(
            text=text, message_id=number, date=datetime.now(timezone.utc),
            chat=NS(type="private", id=sender, title=None),
            from_user=NS(id=sender, full_name="Fixture user", is_bot=False),
            message_thread_id=None, reply_to_message=None, business_connection_id=None,
            entities=entities, get_bot=lambda: raw_bot,
        )
        return NS(message=message, effective_message=message, update_id=number)

    async def deliver(message, *, command=True):
        if command:
            await adapter._handle_command(message, context)
        else:
            await adapter._handle_text_message(message, context)
            for task in tuple(adapter._pending_text_batch_tasks.values()):
                await task

    yield NS(update=update, deliver=deliver, send=bot.send_message, reserve=reserve,
             save_feedback=save_feedback, hook=command_hook, config=platform_config)
    runner._handle_message_with_agent.assert_not_awaited()


def _protected_text(call):
    assert call.kwargs["chat_id"] == 42
    assert call.kwargs["protect_content"] is True
    assert call.kwargs["link_preview_options"].is_disabled is True
    return call.kwargs["text"]


@pytest.mark.asyncio
async def test_owner_discovery_and_exact_result(owner_discovery, caplog):
    preview = owner_discovery
    discovery = preview.update(COMMAND, 7)
    with caplog.at_level(logging.INFO, logger=plugin.__name__):
        await preview.deliver(discovery)
        await preview.deliver(discovery)
        preview.send.assert_awaited_once()
        text = _protected_text(preview.send.await_args)
        assert text.count(DESTINATION) == 1
        assert f"{COMMAND} result" in text
        assert preview.hook.call_args.args[1]["args"] == ""

        await preview.deliver(preview.update(f"{COMMAND} result", 8))
        assert preview.send.await_count == 2
        assert _protected_text(preview.send.await_args) == f"Private preview. {DESTINATION}"

    assert DESTINATION not in caplog.text
    preview.reserve.assert_not_awaited()
    preview.save_feedback.assert_not_called()


@pytest.mark.asyncio
async def test_owner_punctuation_and_unrecognized_text_get_static_guidance(owner_discovery):
    preview = owner_discovery
    for number, (text, command) in enumerate([
        (f"{COMMAND} result.", True),
        (f"{COMMAND} result.", False),
        (COMMAND, False),
        (f"{COMMAND} result", False),
    ], start=7):
        update = preview.update(text, number, command=command)
        await preview.deliver(update, command=command)
        await preview.deliver(update, command=command)

    assert preview.send.await_count == 4
    replies = {_protected_text(call) for call in preview.send.await_args_list}
    assert len(replies) == 1
    reply = replies.pop()
    assert COMMAND in reply
    assert "://" not in reply
    preview.reserve.assert_not_awaited()
    preview.save_feedback.assert_not_called()


@pytest.mark.asyncio
async def test_owner_discovery_obeys_source_and_dispatch_gates(owner_discovery, monkeypatch):
    preview = owner_discovery
    await preview.deliver(preview.update(COMMAND, 7, sender=43))
    await preview.deliver(preview.update(COMMAND, 8, raw_bot=NS(id=56)))
    await preview.deliver(preview.update(f"{COMMAND} result.", 9, command=False, sender=43), command=False)
    with monkeypatch.context() as profile:
        profile.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "custom")
        await preview.deliver(preview.update(COMMAND, 10))
    with monkeypatch.context() as authorization:
        authorization.setenv("TELEGRAM_ALLOWED_USERS", "43")
        await preview.deliver(preview.update(COMMAND, 11))

    preview.config.extra["allow_admin_from"] = ["43"]
    await preview.deliver(preview.update(COMMAND, 12))
    preview.config.extra["allow_admin_from"] = ["42"]
    preview.hook.return_value = {"decision": "deny"}
    denied = preview.update(f"{COMMAND} result.", 13, command=False)
    await preview.deliver(denied, command=False)
    preview.hook.return_value = None
    await preview.deliver(denied, command=False)

    preview.send.assert_not_awaited()
    preview.reserve.assert_not_awaited()
    preview.save_feedback.assert_not_called()


@pytest.mark.asyncio
async def test_owner_named_build_and_feedback_still_dispatch(owner_discovery):
    preview = owner_discovery
    build = preview.update(f"{COMMAND} build", 7)
    await preview.deliver(build)
    preview.reserve.assert_awaited_once_with(build.message.date.timestamp())
    assert _protected_text(preview.send.await_args) == "Private build reserved. Review required before publication."

    await preview.deliver(preview.update(f"{COMMAND} feedback Add a reset button.", 8))
    preview.save_feedback.assert_called_once_with((42, 56, DESTINATION), "Add a reset button.")
    assert _protected_text(preview.send.await_args) == "Change request saved for review. No build started."
    assert preview.send.await_count == 2
