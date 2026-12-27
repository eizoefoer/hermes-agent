"""Only a new, exact owner command can consume the private result."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from gateway.factory_result_bot import _admits_message, _wait_for_command


def message(when, **changes):
    fields = dict(
        date=when, text="/factory_preview result", chat=NS(type="private", id=42),
        from_user=NS(is_bot=False, id=42),
        entities=[NS(type="bot_command", offset=0, length=len("/factory_preview"))],
    )
    return NS(**dict(fields, **changes))


def test_only_fresh_direct_owner_command_is_admitted():
    now = datetime.now(timezone.utc)
    ready = now - timedelta(seconds=10)
    assert _admits_message(message(now), 42, ready)
    for invalid in (
        None, message(ready), message(now + timedelta(minutes=1)), message(now, entities=[]),
        message(now, text="/factory_preview result extra"), message(now, message_thread_id=1),
        message(now, chat=NS(type="group", id=42)), message(now, from_user=NS(is_bot=False, id=7)),
        message(now, edit_date=now), message(now, external_reply=True), message(now, forward_origin=True),
        message(now, entities=[NS(type="bot_command", offset=1, length=len("/factory_preview"))]),
    ):
        assert not _admits_message(invalid, 42, ready)


def test_poll_consumes_only_matching_message_and_skips_other_update_types():
    offsets = []

    async def updates(*, offset, limit, timeout, allowed_updates):
        assert (limit, timeout, allowed_updates) == (1, 5, ("message",))
        offsets.append(offset)
        now = datetime.now(timezone.utc)
        sequence = [None, message(now, text="/start"), message(now)]
        return [NS(update_id=100 + len(offsets), message=sequence[len(offsets) - 1])]

    asyncio.run(_wait_for_command(NS(get_updates=updates), 42))
    assert offsets == [None, 102, 103]
