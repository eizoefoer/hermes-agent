"""The extension must not send via a command string or a session snapshot alone."""
import asyncio
import logging
import os
import socket
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from gateway import factory_owner_preview as plugin
from gateway import factory_result_bot as result_bot


class Source(NS):
    pass


def _registered_preview(action):
    ctx = NS()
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
