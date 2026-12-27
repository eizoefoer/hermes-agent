"""Optional operator-installed plugin for the existing Telegram connection.

Stage this file as __init__.py, factory_owner_preview.yaml as plugin.yaml and
the two sibling Factory modules from the same release. Keep the operator's
result.json local and private. No Telegram credentials or new polling loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import stat
import struct
import time
import weakref
from datetime import datetime, timezone
from pathlib import Path

from .factory_pilot import matches_private_result
from .factory_result_bot import _RESERVED, _admits_message, _reply, _reserve_build

_LOG = logging.getLogger(__name__)
_CAPACITY_HELD = "Private build held for capacity. No work started."
_UNAVAILABLE = (
    "No prepared build is available. This request started no work. "
    "Send /factory_preview result for the last reviewed preview."
)
_UNCERTAIN = (
    "A build may already be reserved. Do not retry. "
    "Have the operator check the saved request."
)


def _private_bytes(path, *, mode=None):
    effective_uid = getattr(os, "geteuid", None)
    if effective_uid is None or not hasattr(os, "O_NOFOLLOW"):
        raise RuntimeError("Private result delivery requires local file ownership checks.")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024
                or info.st_uid != effective_uid() or info.st_mode & 0o077
                or (mode is not None and stat.S_IMODE(info.st_mode) != mode)):
            raise ValueError("Expected a private operator receipt.")
        return stream.read(1025)


def _read_result():
    record = json.loads(_private_bytes(Path(__file__).with_name("result.json")))
    if set(record) != {"owner_id", "bot_id", "brief_sha256", "url"}:
        raise ValueError("Unexpected receipt fields.")
    owner, bot = record["owner_id"], record["bot_id"]
    if (type(owner) is not int or type(bot) is not int or min(owner, bot) <= 0 or bot == owner
            or not matches_private_result(bytes.fromhex(record["brief_sha256"]), record["url"])):
        raise ValueError("Unverified Factory destination.")
    return owner, bot, record["url"]


async def _request_build(sent_at):
    """Connect only to the one local operator waiting for this gateway."""
    directory = Path(__file__).resolve().parents[2] / "factory-build"
    uid = getattr(os, "geteuid")()
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return "unavailable"
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != uid or directory.resolve(strict=True) != directory):
        raise ValueError("Expected an operator-only directory.")
    offer = directory / "offer"
    try:
        raw = _private_bytes(offer, mode=0o400)
    except FileNotFoundError:
        return "unavailable"
    match = re.fullmatch(
        rb"([0-9a-f]{64}) ([1-9][0-9]{0,9}) ([1-9][0-9]{0,9}) ([1-9][0-9]{0,11}) ([1-9][0-9]{0,11})\n",
        raw,
    )
    if not match:
        raise ValueError("Unrecognized build offer.")
    pin = match[1].decode("ascii")
    operator, gateway, created, expires = map(int, match.groups()[1:])
    now = time.time()
    if (gateway != os.getpid() or not 5 <= expires - created <= 900
            or not created < sent_at <= now < expires or now - sent_at > 30):
        raise ValueError("No current offer for this command.")
    address = directory / "request.sock"
    node = address.lstat()
    if (not stat.S_ISSOCK(node.st_mode) or stat.S_IMODE(node.st_mode) != 0o600
            or node.st_uid != uid or node.st_nlink != 1):
        raise ValueError("Expected a private operator stream.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.setblocking(False)
        async with asyncio.timeout(5):
            await asyncio.get_running_loop().sock_connect(channel, str(address))
        peer = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        pid, peer_uid, _ = struct.unpack("iII", peer)
        if (pid != operator or peer_uid != uid or not os.path.samestat(node, address.lstat())
                or _private_bytes(offer, mode=0o400) != raw or time.time() >= expires):
            raise ValueError("Build operator changed.")
        try:
            return await _reserve_build(channel, pin)
        except (OSError, RuntimeError):
            # The operator may have committed before the acknowledgement was lost.
            return "uncertain"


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
        text = getattr(event, "text", None)
        if text not in ("/factory_preview result", "/factory_preview build"):
            return
        try:
            action = text.split(" ")[1]
            source, raw = event.source, event.raw_message
            bot = _direct_bot(source, owner, bot_id)
            if (bot is None or raw.get_bot() is not bot or raw.business_connection_id is not None
                    or not _admits_message(raw, owner, ready, result=action == "result", named_build=action == "build")
                    or event.internal is not False or event.message_type.value != "command"
                    or type(raw.message_id) is not int or raw.message_id <= last_id
                    or str(raw.message_id) != source.message_id or event.message_id != source.message_id):
                return
            last_id = raw.message_id
            pending = weakref.ref(source), time.monotonic() + 30, action, raw.date.timestamp()
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return

    async def dispatch(args, *, source=None, platform=None):
        # Only the normal authorized slash-command path can spend a witness.
        nonlocal pending
        if pending is None or source is None or pending[0]() is not source:
            return
        _, expires, action, sent_at = pending
        pending = None
        try:
            if (platform != "telegram" or args != action or time.monotonic() >= expires
                    or source.message_id != str(last_id)):
                return
            bot = _direct_bot(source, owner, bot_id)
            if bot is None or _read_result() != (owner, bot_id, destination):
                return
            # PTB logs complete API parameters and responses at debug level.
            if bot._LOGGER.isEnabledFor(logging.DEBUG):
                _LOG.warning("Factory owner delivery disabled during transport debug logging")
                return
            if action == "build":
                status = await _request_build(sent_at)
                if status == "unavailable":
                    await _reply(bot, owner, _UNAVAILABLE)
                    _LOG.info("Factory owner no-offer notice confirmed")
                elif status == "uncertain":
                    await _reply(bot, owner, _UNCERTAIN)
                    _LOG.info("Factory owner reservation uncertainty notice confirmed")
                elif status == "held":
                    await _reply(bot, owner, _CAPACITY_HELD)
                    _LOG.info("Factory owner build capacity hold confirmed")
                elif status == "accepted":
                    await _reply(bot, owner, _RESERVED)
                    _LOG.info("Factory owner build reservation confirmed")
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
        "factory_preview", dispatch, description="Read a private result or request a prepared build",
        busy_policy="dispatch",
    ) is None:
        raise RuntimeError("Factory command unavailable.")
    ctx.register_hook("pre_gateway_dispatch", observe)
