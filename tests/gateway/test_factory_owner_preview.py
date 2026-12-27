"""The extension must not send via a command string or a session snapshot alone."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from gateway import factory_owner_preview as plugin


class Source(NS):
    pass


def test_only_the_observed_native_source_can_spend_the_reply(monkeypatch):
    ctx = NS()
    bindings = {}
    ctx.register_command = lambda name, handler, **kwargs: bindings.update(command=handler, **kwargs) or True
    ctx.register_hook = lambda name, hook: bindings.update(observe=hook)
    reserve = AsyncMock()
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
        observe(11, "build")
        await build()
        observe(11, "build")
        await build()
        reserve.assert_awaited_once_with(raw.date.timestamp())
        assert reply.await_count == 2
        reply.assert_awaited_with(bot, 42, "Private build reserved. Review required before publication.")

    asyncio.run(run())
