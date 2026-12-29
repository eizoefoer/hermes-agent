"""The extension must not send via a command string or a session snapshot alone."""
import asyncio
import hashlib
import json
import logging
import os
import socket
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import factory_owner_preview as plugin
from gateway import factory_result_bot as result_bot


class Source(NS):
    pass


@pytest.mark.asyncio
async def test_operator_plugin_dispatches_native_owner_commands(monkeypatch, tmp_path):
    import telegram

    from gateway import pairing
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.hooks import HookRegistry
    from gateway.platforms.telegram import TelegramAdapter
    from gateway.run import GatewayRunner
    from gateway.session import SessionStore
    from hermes_cli import plugins
    from hermes_cli.profiles import get_active_profile_name

    home = tmp_path / ".hermes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42,43")
    monkeypatch.delenv("HERMES_ENABLE_PROJECT_PLUGINS", raising=False)
    assert get_active_profile_name() == "default"
    plugin_dir = home / "plugins" / "factory-owner-preview"
    plugin_dir.mkdir(parents=True)
    (home / "config.yaml").write_text("plugins:\n  enabled: [factory-owner-preview]\n", encoding="utf-8")
    manifest = Path(plugin.__file__).with_suffix(".yaml")
    (plugin_dir / "plugin.yaml").write_bytes(manifest.read_bytes())
    (plugin_dir / "__init__.py").write_text(
        "from gateway.factory_owner_preview import register\n", encoding="utf-8",
    )
    url = "https://fixture.invalid/private-receipt"
    reserve = AsyncMock(return_value="accepted")
    monkeypatch.setattr(plugin, "_read_result", lambda: (42, 56, url))
    monkeypatch.setattr(plugin, "_request_build", reserve)
    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, "_plugin_manager", manager)
    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", lambda: tmp_path / "no-bundled-plugins")
    monkeypatch.setattr(manager, "_scan_entry_points", lambda: [])
    manager.discover_and_load()
    installed = next(item for item in manager.list_plugins() if item["name"] == "factory-owner-preview")
    assert installed["source"] == "user" and installed["enabled"], installed["error"]

    async def send_message(**kwargs):
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=99,
                  has_protected_content=kwargs["protect_content"])

    platform_config = PlatformConfig(enabled=True)
    adapter = TelegramAdapter(platform_config)
    bot = NS(id=56, username="fixture_bot", _LOGGER=NS(isEnabledFor=lambda level: False),
             send_message=AsyncMock(side_effect=send_message), get_updates=AsyncMock())
    adapter._bot = bot
    adapter._app = NS(bot=bot)
    context = NS(application=adapter._app, bot=bot)

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: platform_config}, unauthorized_dm_behavior="ignore",
    )
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = SessionStore(home / "sessions", runner.config)
    monkeypatch.setattr(pairing, "PAIRING_DIR", home / "pairing")
    runner.pairing_store = pairing.PairingStore()
    runner.hooks = HookRegistry()
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._queue_or_replace_pending_event = Mock()
    runner._handle_message_with_agent = AsyncMock(side_effect=AssertionError("unexpected agent turn"))
    command_hook = Mock(return_value=None)
    runner.hooks._handlers["command:factory_preview"] = [command_hook]
    adapter.set_message_handler(runner._handle_message)
    adapter.set_busy_session_handler(runner._handle_active_session_busy_message)

    def update(action, number, *, sender=42, raw_bot=bot):
        message = NS(
            text=f"/factory_preview {action}", message_id=number, date=datetime.now(timezone.utc),
            chat=NS(type="private", id=sender, title=None),
            from_user=NS(id=sender, full_name="Fixture user", is_bot=False),
            message_thread_id=None, reply_to_message=None, business_connection_id=None,
            entities=[NS(type="bot_command", offset=0, length=len("/factory_preview"))],
            get_bot=lambda: raw_bot,
        )
        return NS(message=message, effective_message=message, update_id=number)

    with monkeypatch.context() as direct:
        direct.setattr(adapter, "handle_message", runner._handle_message)
        # A non-default profile cannot use the ordinary extension, but the
        # separately provisioned pilot must still reach its own access checks.
        with monkeypatch.context() as custom:
            custom.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "custom")
            await adapter._handle_command(update("result", 5), context)
            pilot = NS(owner_id=42, result=(b"fixed", url), submit_approved_brief=AsyncMock(return_value=None))
            custom.setattr(runner, "_private_factory_pilot", pilot, raising=False)
            await adapter._handle_command(update("result", 6), context)
            pilot.submit_approved_brief.assert_awaited_once_with(b"fixed")
            bot.send_message.assert_not_awaited()
        command_hook.reset_mock()
        result = update("result", 7)
        await adapter._handle_command(result, context)
        assert _protected_reply(bot.send_message) == f"Private preview. {url}"
        event_type, details = command_hook.call_args.args
        assert event_type == "command:factory_preview" and details["args"] == "result"

        await adapter._handle_command(result, context)
        await adapter._handle_command(update("build", 8, sender=43), context)
        await adapter._handle_command(update("build", 9, raw_bot=NS(id=56)), context)
        platform_config.extra["allow_admin_from"] = ["43"]
        command_hook.reset_mock()
        await adapter._handle_command(update("build", 10), context)
        command_hook.assert_not_called()
        platform_config.extra["allow_admin_from"] = ["42"]
        command_hook.return_value = {"decision": "deny"}
        await adapter._handle_command(update("build", 11), context)
        command_hook.assert_called_once()
        command_hook.return_value = None
        reserve.assert_not_awaited()
        assert _protected_reply(bot.send_message) == f"Private preview. {url}"

        build = update("build", 12)
        await adapter._handle_command(build, context)
        await adapter._handle_command(build, context)
        reserve.assert_awaited_once_with(build.message.date.timestamp())
        assert bot.send_message.await_count == 2
        assert bot.send_message.await_args.kwargs["text"] == (
            "Private build reserved. Review required before publication."
        )

    key = runner._session_key_for_source(adapter.build_source("42", user_id="42"))
    busy = NS(interrupt=Mock())
    runner._running_agents[key] = busy
    guard = adapter._active_sessions[key] = asyncio.Event()
    await adapter._handle_command(update("build", 13), context)
    assert not adapter._pending_messages and not guard.is_set()
    busy.interrupt.assert_not_called()
    runner._queue_or_replace_pending_event.assert_not_called()
    runner._handle_message_with_agent.assert_not_awaited()
    reserve.assert_awaited_once()
    assert bot.send_message.await_count == 2
    bot.get_updates.assert_not_called()


def _registered_preview(action, *, released=False):
    ctx = NS(register_rpc=Mock()) if released else NS()
    bindings = {}
    ctx.register_command = lambda name, handler, **kwargs: bindings.update(command=handler, **kwargs) or True
    ctx.register_hook = lambda name, hook: bindings.update(observe=hook)
    plugin.register(ctx)
    assert bindings["busy_policy"] == "dispatch"
    bot = NS(id=56, _LOGGER=NS(isEnabledFor=lambda level: False))
    adapter = NS(_bot=bot)
    source = Source(
        platform=NS(value="telegram"), chat_type="dm", chat_id="42", user_id="42", is_bot=False,
        profile=None, thread_id=None, message_id="7", profile_route_rejected=False,
        delivered_via_upstream_relay=False, _transport_adapter_ref=lambda: adapter,
    )
    raw = NS(
        text=f"/factory_preview {action}", from_user=NS(id=42, is_bot=False), message_id=7,
        date=datetime.now(timezone.utc), chat=NS(type="private", id=42), get_bot=lambda: bot,
        business_connection_id=None, entities=[NS(type="bot_command", offset=0, length=16)],
    )
    event = NS(text=raw.text, raw_message=raw, message_type=NS(value="command"),
               source=source, message_id="7", internal=False)
    return bindings, bot, event


@pytest.mark.parametrize("status,unconfirmed,expected_reply,expected_log", [
    ("accepted", False, "Private build reserved. Review required before publication.",
     "Factory owner build reservation confirmed"),
    ("held", False, "Private build held for capacity. No work started.",
     "Factory owner build capacity hold confirmed"),
    ("held", True, "Private build held for capacity. No work started.",
     "Factory owner delivery unconfirmed"),
])
def test_only_the_observed_native_source_can_spend_the_reply(
    monkeypatch, caplog, status, unconfirmed, expected_reply, expected_log,
):
    reserve = AsyncMock(return_value=status)
    monkeypatch.setattr(plugin, "_request_build", reserve)
    reply = AsyncMock()
    monkeypatch.setattr(plugin, "_reply", reply)
    monkeypatch.setattr(plugin, "_read_result", lambda: (42, 56, "fixture"))
    bindings, bot, event = _registered_preview("result")
    source, raw = event.source, event.raw_message

    async def run():
        async def dispatch(src):
            await bindings["command"]("result", source=src, platform="telegram")

        await dispatch(source)
        for field in ("internal", "profile_route_rejected", "delivered_via_upstream_relay"):
            target = event if field == "internal" else source
            setattr(target, field, True)
            bindings["observe"](event=event)
            setattr(target, field, False)
            await dispatch(source)
        reply.assert_not_awaited()
        bindings["observe"](event=event)
        await dispatch(Source(**vars(source)))
        reply.assert_not_awaited()
        await dispatch(source)
        bindings["observe"](event=event)
        await dispatch(source)
        reply.assert_awaited_once_with(bot, 42, "Private preview. fixture")

        # A result witness cannot be upgraded into build authority, nor can
        # the original command be spent again after a mismatched dispatch.
        def observe(number, action):
            event.text = raw.text = "/factory_preview " + action
            event.message_id = source.message_id = str(number)
            raw.message_id = number
            bindings["observe"](event=event)

        async def build():
            await bindings["command"]("build", source=source, platform="telegram")

        observe(8, "result")
        await build()
        observe(9, "build")
        await dispatch(source)
        await build()
        observe(10, "build arguments")
        await build()
        reserve.assert_not_awaited()
        caplog.clear()
        if unconfirmed:
            reply.side_effect = RuntimeError("private transport data")
        observe(11, "build")
        await build()
        observe(11, "build")
        await build()
        reserve.assert_awaited_once_with(raw.date.timestamp())
        assert reply.await_count == 2
        reply.assert_awaited_with(bot, 42, expected_reply)
        assert [record.message for record in caplog.records if record.name == plugin.__name__] == [expected_log]

    with caplog.at_level(logging.INFO, logger=plugin.__name__):
        asyncio.run(run())


async def _send_local_response(peer, response):
    peer.setblocking(False)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        request = bytearray()
        while part := await loop.sock_recv(peer, 128):
            request.extend(part)
        assert request == b"build " + b"a" * 64 + b"\n"
        await loop.sock_sendall(peer, response)
        peer.shutdown(socket.SHUT_WR)


@pytest.fixture
def owner_build_preview(monkeypatch):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    # The gateway suite substitutes the optional Telegram package. Keep the
    # options passed by the handler inspectable with or without that package.
    import telegram

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    destination = "https://fixture.invalid/private-receipt"
    monkeypatch.setattr(plugin, "_read_result", lambda: (42, 56, destination))
    bindings, bot, event = _registered_preview("build")

    async def send_message(**kwargs):
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=8,
                  has_protected_content=True)

    bot.send_message = AsyncMock(side_effect=send_message)

    async def dispatch():
        # Replay of the same raw update must not trigger a repeat send or request.
        for _ in range(2):
            bindings["observe"](event=event)
            assert await bindings["command"]("build", source=event.source, platform="telegram") is None

    # The AF_UNIX pathname must fit even when pytest state paths are long.
    with tempfile.TemporaryDirectory(prefix="hfb-", dir="/tmp") as root:
        path = Path(root).resolve()
        monkeypatch.setattr(plugin, "__file__", str(path / "plugins" / "preview" / "__init__.py"))
        sent = int(event.raw_message.date.timestamp())
        offer = f"{'a' * 64} {os.getpid()} {os.getpid()} {sent - 5} {sent + 120}\n"
        yield path / "factory-build", offer, dispatch, bot.send_message, destination


def _protected_reply(send):
    assert send.await_count == 1
    message = send.await_args.kwargs
    assert message["chat_id"] == 42
    assert message["protect_content"] is True
    assert message["link_preview_options"].is_disabled is True
    return message["text"]


@pytest.mark.asyncio
async def test_owner_menu_binds_private_review_and_omits_drift(monkeypatch, tmp_path):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    import telegram

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    monkeypatch.setattr(plugin, "__file__", str(tmp_path / "__init__.py"))
    monkeypatch.setattr(plugin, "_validated_result", lambda *, released: (42, 56, "fixture", "a" * 64))
    policy = tmp_path / "result.json"
    policy.write_bytes(b"fixture")
    policy.chmod(0o400)
    path = tmp_path / "review.json"
    record = dict(result_sha256=hashlib.sha256(policy.read_bytes()).hexdigest(),
                  status_sha256="f" * 64, rejections=[3, 1], matched_cases=16,
                  lesson="inline-restricted-arithmetic", selection="rolled_back")

    def write(**changes):
        path.unlink(missing_ok=True)
        path.write_text(json.dumps(dict(record, **changes), sort_keys=True) + "\n", encoding="ascii")
        path.chmod(0o400)

    write()
    bindings, bot, event = _registered_preview("", released=True)
    bot.send_message = AsyncMock(side_effect=lambda **kw: NS(
        chat=NS(type="private", id=42), text=kw["text"], message_id=80, has_protected_content=True))

    async def menu(number):
        event.text = event.raw_message.text = "/factory_preview"
        event.raw_message.message_id = number
        event.message_id = event.source.message_id = str(number)
        bindings["observe"](event=event)
        await bindings["command"]("", source=event.source, platform="telegram")

    event.source.chat_id = "43"
    await menu(7)
    bot.send_message.assert_not_awaited()
    event.source.chat_id = "42"
    await menu(8)
    await menu(8)
    text = _protected_reply(bot.send_message)
    assert "3 and 1 source issues" in text and "matched all 16 cases" in text
    assert "withdrawn" in text and record["status_sha256"] not in text
    bot.send_message.reset_mock()
    write(matched_cases=17)
    await menu(9)
    plain = _protected_reply(bot.send_message)
    assert "Private preview. fixture" in plain and "Review:" not in plain
    for invalid in (dict(result_sha256="0" * 64), dict(rejections=[True, 1]),
                    dict(selection="active"), dict(extra="private")):
        write(**invalid)
        assert plugin._owner_review() is None
    path.unlink()
    assert plugin._owner_review() is None


@pytest.fixture
def owner_feedback_preview(monkeypatch, tmp_path, caplog):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    import telegram

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    plugin_dir = tmp_path / "plugins" / "factory-owner-preview"
    plugin_dir.mkdir(parents=True, mode=0o700)
    plugin_dir.chmod(0o700)
    monkeypatch.setattr(plugin, "__file__", str(plugin_dir / "__init__.py"))
    brief_sha256 = "a" * 64
    receipt = plugin_dir / "result.json"
    receipt.write_text(json.dumps({
        "owner_id": 42, "bot_id": 56, "brief_sha256": brief_sha256, "url": "fixture",
    }), encoding="utf-8")
    receipt.chmod(0o600)
    monkeypatch.setattr(
        plugin, "matches_private_result",
        lambda digest, url: (digest, url) == (bytes.fromhex(brief_sha256), "fixture"),
    )
    reserve = AsyncMock(side_effect=AssertionError("feedback attempted to request a build"))
    monkeypatch.setattr(plugin, "_request_build", reserve)
    bindings, bot, event = _registered_preview("feedback")

    async def send_message(**kwargs):
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=99,
                  has_protected_content=kwargs["protect_content"])

    bot.send_message = AsyncMock(side_effect=send_message)

    def set_message(action, number):
        event.text = event.raw_message.text = f"/factory_preview {action}"
        event.message_id = event.source.message_id = str(number)
        event.raw_message.message_id = number

    def observe():
        bindings["observe"](event=event)

    async def dispatch(action, source=event.source):
        assert await bindings["command"](action, source=source, platform="telegram") is None

    with caplog.at_level(logging.INFO, logger=plugin.__name__):
        yield NS(
            event=event, set_message=set_message, observe=observe, dispatch=dispatch,
            send=bot.send_message, path=tmp_path / "factory-feedback" / f"{brief_sha256}.json",
            brief_sha256=brief_sha256,
        )
    reserve.assert_not_called()
    for call in bot.send_message.await_args_list:
        assert call.kwargs["chat_id"] == 42
        assert call.kwargs["protect_content"] is True
        assert call.kwargs["link_preview_options"].is_disabled is True


@pytest.mark.asyncio
async def test_owner_feedback_help_and_review_only_receipt(owner_feedback_preview, caplog):
    preview = owner_feedback_preview
    await preview.dispatch("feedback")
    preview.send.assert_not_awaited()
    preview.observe()
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()
    await preview.dispatch("feedback")
    assert "/factory_preview feedback" in _protected_reply(preview.send)
    assert not preview.path.parent.exists()

    request = "Add a reset button."
    action = f"feedback {request}"
    preview.send.reset_mock()
    preview.set_message(action, 8)
    await preview.dispatch(action)
    preview.observe()
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()
    await preview.dispatch(action)
    reply = _protected_reply(preview.send).casefold()
    assert "saved" in reply and "review" in reply

    path = preview.path
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    info = path.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    original = path.read_bytes()
    record = json.loads(original)
    assert record["brief_sha256"] == preview.brief_sha256
    assert record["request"] == request
    assert record["state"] == "review_required"
    assert record["live_dispatch_authorized"] is False

    replacement = "Move the reset button."
    for number, duplicate in enumerate((action, f"feedback {replacement}"), start=9):
        preview.set_message(duplicate, number)
        preview.observe()
        await preview.dispatch(duplicate)
        assert path.read_bytes() == original
        current = path.stat()
        assert (current.st_ino, current.st_mtime_ns) == (info.st_ino, info.st_mtime_ns)
    assert list(path.parent.iterdir()) == [path]
    for private in (request, replacement, preview.brief_sha256, str(path)):
        assert private.casefold() not in caplog.text.casefold()
        assert all(private.casefold() not in call.kwargs["text"].casefold()
                   for call in preview.send.await_args_list)


@pytest.mark.asyncio
async def test_owner_feedback_witness_only_authorizes_its_message(owner_feedback_preview):
    preview = owner_feedback_preview
    action = "feedback Add a reset button."
    preview.set_message("result", 7)
    preview.observe()
    await preview.dispatch(action)
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()

    preview.set_message(action, 8)
    preview.observe()
    await preview.dispatch(action, source=Source(**vars(preview.event.source)))
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()
    await preview.dispatch("feedback Move the reset button.")
    await preview.dispatch(action)
    preview.observe()
    await preview.dispatch(action)
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()

    preview.set_message(action, 9)
    preview.observe()
    await preview.dispatch(action)
    assert preview.path.is_file()
    _protected_reply(preview.send)

    # Simulate review removing the pending record. The same update must still be spent.
    preview.path.unlink()
    preview.observe()
    await preview.dispatch(action)
    assert not preview.path.exists()
    preview.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_sender", ["non-owner", "wrong bot", "forged raw text", "relay"])
async def test_owner_feedback_requires_direct_owner_transport(owner_feedback_preview, invalid_sender):
    preview = owner_feedback_preview
    action = "feedback Add a reset button."
    preview.set_message(action, 7)
    event = preview.event
    if invalid_sender == "non-owner":
        event.source.user_id = event.source.chat_id = "43"
        event.raw_message.from_user.id = event.raw_message.chat.id = 43
    elif invalid_sender == "wrong bot":
        event.raw_message.get_bot = lambda: NS(id=56)
    elif invalid_sender == "forged raw text":
        event.raw_message.text = "/factory_preview feedback Move the reset button."
    else:
        event.source.delivered_via_upstream_relay = True

    preview.observe()
    await preview.dispatch(action)
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    pytest.param("\nSecond line.", id="multiline"),
    pytest.param("x" * 4096, id="overlong"),
])
async def test_owner_feedback_rejects_invalid_request(owner_feedback_preview, suffix, caplog):
    preview = owner_feedback_preview
    request_prefix = "Add a reset button."
    action = f"feedback {request_prefix}{suffix}"
    preview.set_message(action, 7)
    preview.observe()
    await preview.dispatch(action)
    assert not preview.path.exists()
    assert request_prefix.casefold() not in caplog.text.casefold()
    assert all(request_prefix.casefold() not in call.kwargs["text"].casefold()
               for call in preview.send.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("linked_node", ["directory", "receipt"])
async def test_owner_feedback_does_not_follow_symlinks(owner_feedback_preview, tmp_path, linked_node):
    preview = owner_feedback_preview
    target = tmp_path / "elsewhere"
    if linked_node == "directory":
        target.mkdir(mode=0o700)
        link = preview.path.parent
        link.symlink_to(target, target_is_directory=True)
    else:
        preview.path.parent.mkdir(mode=0o700)
        link = preview.path
        link.symlink_to(target)

    action = "feedback Add a reset button."
    preview.set_message(action, 7)
    preview.observe()
    await preview.dispatch(action)
    assert link.is_symlink()
    assert link.readlink() == target
    if linked_node == "directory":
        assert not list(target.iterdir())
    else:
        assert not target.exists()
    assert all("saved" not in call.kwargs["text"].casefold()
               for call in preview.send.await_args_list)


@pytest.mark.parametrize("offer_state", ["no directory", "no offer", "invalid offer", "symlink"])
def test_owner_build_with_no_usable_offer(owner_build_preview, offer_state, monkeypatch, caplog):
    directory, offer, dispatch, send, destination = owner_build_preview
    if offer_state != "no directory":
        directory.mkdir(mode=0o700)
    marker = directory / "offer"
    if offer_state == "invalid offer":
        marker.write_text("invalid-offer-fixture\n")
        marker.chmod(0o400)
    if offer_state == "symlink":
        original = directory / "original"
        original.write_text(offer)
        original.chmod(0o400)
        marker.symlink_to(original)

    async def run():
        connect = AsyncMock(side_effect=AssertionError("Unexpected build connection"))
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_connect", connect)
        await dispatch()
        connect.assert_not_awaited()

    with caplog.at_level(logging.INFO, logger=plugin.__name__), socket.socket(socket.AF_UNIX) as listener:
        # A ready socket would expose a regression that admits an invalid or linked offer.
        if directory.exists():
            address = directory / "request.sock"
            listener.bind(str(address))
            address.chmod(0o600)
            listener.listen()
        asyncio.run(run())
    if offer_state in ("invalid offer", "symlink"):
        send.assert_not_awaited()
        reply = ""
    else:
        reply = _protected_reply(send)
        assert "no work" in reply.lower()
        assert "/factory_preview result" in reply
        assert "://" not in reply
    for private in (destination, str(directory), offer.split()[0], "invalid-offer-fixture"):
        assert private not in reply and private not in caplog.text


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="requires Linux local peer credentials")
@pytest.mark.parametrize("response", [
    pytest.param(b"", id="lost"),
    pytest.param(b"invalid-ack-fixture", id="malformed"),
])
def test_owner_build_with_unconfirmed_ack(owner_build_preview, response, monkeypatch, caplog):
    directory, offer, dispatch, send, destination = owner_build_preview
    directory.mkdir(mode=0o700)
    marker = directory / "offer"
    marker.write_text(offer)
    marker.chmod(0o400)

    async def run(listener):
        loop = asyncio.get_running_loop()
        connect = AsyncMock(wraps=loop.sock_connect)
        monkeypatch.setattr(loop, "sock_connect", connect)

        async def respond():
            async with asyncio.timeout(2):
                peer, _ = await loop.sock_accept(listener)
                with peer:
                    await _send_local_response(peer, response)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(respond())
            await dispatch()
        assert connect.await_count == 1

    address = directory / "request.sock"
    with caplog.at_level(logging.INFO, logger=plugin.__name__), socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(address))
        address.chmod(0o600)
        listener.listen()
        listener.setblocking(False)
        asyncio.run(run(listener))

    reply = _protected_reply(send)
    assert "may already be reserved" in reply.lower()
    assert "do not retry" in reply.lower()
    assert "://" not in reply
    for private in (destination, str(directory), offer.split()[0], "invalid-ack-fixture"):
        assert private not in reply and private not in caplog.text


@pytest.mark.parametrize("response", [
    b"held " + b"a" * 64 + b"\n",
    b"held " + b"a" * 64 + b"\nextra",
    b"held " + b"b" * 64 + b"\n",
    b"held " + b"a" * 64,
])
def test_local_hold_ack_requires_exact_pin_and_frame(response):
    async def run():
        client, peer = socket.socketpair()
        with client, peer:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(_send_local_response(peer, response))
                if response == b"held " + b"a" * 64 + b"\n":
                    assert await result_bot._reserve_build(client, "a" * 64) == "held"
                else:
                    with pytest.raises(RuntimeError, match="Build reservation unconfirmed"):
                        await result_bot._reserve_build(client, "a" * 64)

    asyncio.run(run())


def test_dedicated_build_session_does_not_acknowledge_hold(monkeypatch):
    monkeypatch.setattr(result_bot, "_admit", AsyncMock(return_value=True))
    reply = AsyncMock()
    monkeypatch.setattr(result_bot, "_reply", reply)

    async def run():
        client, peer = socket.socketpair()
        with client, peer:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(_send_local_response(peer, b"held " + b"a" * 64 + b"\n"))
                with pytest.raises(RuntimeError, match="Build reservation unconfirmed"):
                    await result_bot.run_approved_build(
                        NS(), owner_id=42, expected_username="fixture", channel=client,
                        plan_sha256="a" * 64,
                    )
        reply.assert_not_awaited()

    asyncio.run(run())
