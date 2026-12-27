"""Optional operator-installed plugin for the existing Telegram connection.

Stage this file as __init__.py, factory_owner_preview.yaml as plugin.yaml and
the two sibling Factory modules from the same release. Keep the operator's
result.json local and private. No Telegram credentials or new polling loop.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import time
import weakref
from datetime import datetime, timezone
from pathlib import Path

from .factory_pilot import matches_private_result
from .factory_result_bot import _admits_message, _reply

_LOG = logging.getLogger(__name__)


def _read_result():
    effective_uid = getattr(os, "geteuid", None)
    if effective_uid is None or not hasattr(os, "O_NOFOLLOW"):
        raise RuntimeError("Private result delivery requires local file ownership checks.")
    path = Path(__file__).with_name("result.json")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024
                or info.st_uid != effective_uid() or info.st_mode & 0o077):
            raise ValueError("Expected a private operator receipt.")
        record = json.loads(stream.read(1025))
    if set(record) != {"owner_id", "bot_id", "brief_sha256", "url"}:
        raise ValueError("Unexpected receipt fields.")
    owner, bot = record["owner_id"], record["bot_id"]
    if (type(owner) is not int or type(bot) is not int or min(owner, bot) <= 0 or bot == owner
            or not matches_private_result(bytes.fromhex(record["brief_sha256"]), record["url"])):
        raise ValueError("Unverified Factory destination.")
    return owner, bot, record["url"]


def _direct_bot(source, owner, expected_bot):
    ref = getattr(source, "_transport_adapter_ref", None)
    adapter = ref() if callable(ref) else None
    if (adapter is None or getattr(adapter, "_owner_profile", None) is not None
            or source.platform.value != "telegram" or source.chat_type != "dm"
            or source.is_bot or source.thread_id is not None or source.profile is not None
            or source.user_id != str(owner) or source.chat_id != str(owner)
            or source.delivered_via_upstream_relay or source.profile_route_rejected):
        return None
    bot = adapter._bot
    return bot if bot.id == expected_bot else None


def register(ctx):
    owner, bot_id, destination = _read_result()
    ready = datetime.now(timezone.utc)
    pending = None
    last_id = 0

    def observe(*, event, **_):
        # This hook precedes authorization. It may only witness the exact raw
        # update. Never override routing, send, or retain the message itself.
        nonlocal pending, last_id
        if getattr(event, "text", None) != "/factory_preview result":
            return
        try:
            source, raw = event.source, event.raw_message
            bot = _direct_bot(source, owner, bot_id)
            if (bot is None or raw.get_bot() is not bot or raw.business_connection_id is not None
                    or not _admits_message(raw, owner, ready)
                    or event.internal is not False or event.message_type.value != "command"
                    or type(raw.message_id) is not int or raw.message_id <= last_id
                    or str(raw.message_id) != source.message_id or event.message_id != source.message_id):
                return
            last_id = raw.message_id
            pending = weakref.ref(source), time.monotonic() + 30
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return

    async def result(args, *, source=None, platform=None):
        # Only the normal authorized slash-command path can spend a witness.
        nonlocal pending
        if pending is None or source is None or pending[0]() is not source:
            return
        _, expires = pending
        pending = None
        try:
            if (platform != "telegram" or args != "result" or time.monotonic() >= expires
                    or source.message_id != str(last_id)):
                return
            bot = _direct_bot(source, owner, bot_id)
            if bot is None or _read_result() != (owner, bot_id, destination):
                return
            # PTB logs complete API parameters and responses at debug level.
            if bot._LOGGER.isEnabledFor(logging.DEBUG):
                _LOG.warning("Factory owner delivery disabled during transport debug logging")
                return
            await _reply(bot, owner, "Private preview. " + destination)
        except Exception:
            # Dispatch exceptions can fall through to ordinary agent handling.
            # Never log the transport exception or retry an uncertain send.
            _LOG.warning("Factory owner delivery unconfirmed")
            return
        _LOG.info("Factory owner protected delivery confirmed")

    # A command received mid-turn must never steer or interrupt ordinary work.
    # Some busy dispatches bypass the observer and therefore return no result.
    if ctx.register_command(
        "factory_preview", result, description="Read a private Factory result", busy_policy="dispatch"
    ) is None:
        raise RuntimeError("Factory command unavailable.")
    ctx.register_hook("pre_gateway_dispatch", observe)
