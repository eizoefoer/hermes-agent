"""The extension must not send via a command string or a session snapshot alone."""
import asyncio
import logging
import socket
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from gateway import factory_owner_preview as plugin
from gateway import factory_result_bot as result_bot


class Source(NS):
    pass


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
    ctx = NS()
    bindings = {}
    ctx.register_command = lambda name, handler, **kwargs: bindings.update(command=handler, **kwargs) or True
    ctx.register_hook = lambda name, hook: bindings.update(observe=hook)
    reserve = AsyncMock(return_value=status)
    monkeypatch.setattr(plugin, "_request_build", reserve)
    reply = AsyncMock()
    monkeypatch.setattr(plugin, "_reply", reply)
    monkeypatch.setattr(plugin, "_read_result", lambda: (42, 56, "fixture"))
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
        text="/factory_preview result", from_user=NS(id=42, is_bot=False), message_id=7,
        date=datetime.now(timezone.utc), chat=NS(type="private", id=42), get_bot=lambda: bot,
        business_connection_id=None, entities=[NS(type="bot_command", offset=0, length=16)],
    )
    event = NS(text=raw.text, raw_message=raw, message_type=NS(value="command"),
               source=source, message_id="7", internal=False)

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
