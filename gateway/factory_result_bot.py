"""One owner command per dedicated bot session, with separately provisioned operations."""

from __future__ import annotations

import asyncio
import math
import re
import socket
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal

from .factory_pilot import PracticeAlreadyReserved, ReviewChannel, admits_private_build

if TYPE_CHECKING:
    from telegram import Bot


def fresh_direct_message(message, ready_at: datetime) -> bool:
    date = getattr(message, "date", None)
    # Telegram timestamps have whole-second precision. Skip the startup second too.
    if (
        not isinstance(date, datetime)
        or date.utcoffset() is None
        or not (ready_at < date <= datetime.now(timezone.utc))
    ):
        return False
    if (
        getattr(message, "message_thread_id", None) is not None
        or getattr(message, "external_reply", None) is not None
        or getattr(message, "reply_to_story", None) is not None
    ):
        return False
    return True


def _admits_message(
    message, owner_id: int, ready_at: datetime, *, result: bool = True, named_build: bool = False,
    feedback: bool = False,
) -> bool:
    if not fresh_direct_message(message, ready_at):
        return False
    if not any(
        entity.type == "bot_command"
        and entity.offset == 0
        and entity.length == len("/factory_preview")
        for entity in message.entities
    ):
        return False

    sender = message.from_user
    event = SimpleNamespace(
        message_type=SimpleNamespace(value="command"),
        source=SimpleNamespace(
            platform=SimpleNamespace(value="telegram"),
            chat_type="dm",
            user_id=str(sender.id) if sender else None,
            chat_id=str(message.chat.id),
        ),
        raw_message=message,
        text=message.text,
    )
    return admits_private_build(
        event, owner_id=owner_id, authorized=sender is not None and sender.id == owner_id,
        result=result, named_build=named_build, feedback=feedback,
    )


async def _wait_for_command(bot: Bot, owner_id: int, *, result: bool = True) -> None:
    ready_at = datetime.now(timezone.utc)
    offset = None
    while True:
        for update in await bot.get_updates(offset=offset, limit=1, timeout=5, allowed_updates=("message",)):
            offset = update.update_id + 1
            if _admits_message(update.message, owner_id, ready_at, result=result):
                return
            del update
        await asyncio.sleep(0)


async def _admit(bot, owner_id, expected_username, timeout, *, result):
    if type(owner_id) is not int or owner_id <= 0:
        raise ValueError("A trusted owner ID is required.")
    if type(expected_username) is not str or not expected_username or not expected_username.isascii():
        raise ValueError("An expected Telegram bot username is required.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("A finite positive timeout is required.")

    from telegram.error import TelegramError

    admission = asyncio.timeout(timeout)
    try:
        async with admission:
            identity = await bot.get_me()
            if identity.is_bot is not True or (identity.username or "").casefold() != expected_username.casefold():
                raise RuntimeError("Unexpected Telegram bot identity.")
            if (await bot.get_webhook_info()).url != "":
                raise RuntimeError("The dedicated bot already has a webhook.")

            await _wait_for_command(bot, owner_id, result=result)
    except TimeoutError:
        if admission.expired():
            return False
        raise RuntimeError("Telegram admission failed.") from None
    except (TelegramError, OSError):
        raise RuntimeError("Telegram admission failed.") from None

    return True


async def _reply(bot, owner_id, reply):
    from telegram import LinkPreviewOptions
    from telegram.error import TelegramError

    try:
        async with asyncio.timeout(10):
            sent = await bot.send_message(
                chat_id=owner_id,
                text=reply,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                protect_content=True,
            )
    except (TelegramError, OSError):
        raise RuntimeError("Telegram could not confirm the preview reply.") from None
    if (sent.chat.type != "private" or sent.chat.id != owner_id
            or sent.text != reply or sent.message_id <= 0 or sent.has_protected_content is not True):
        raise RuntimeError("Telegram did not confirm a protected owner reply.")
    return True


async def run(
    bot: Bot, *, owner_id: int, expected_username: str, channel: ReviewChannel, timeout: float = 60.0
) -> bool:
    """Wait for one fresh owner command and return whether its reply was sent.

    The caller owns the dedicated bot's lifetime, its sole polling consumer,
    and the preconnected result channel. The timeout covers admission. A
    successful admission spends the channel once, then sends one reply.
    """
    if type(channel) is not ReviewChannel or channel.owner_id != owner_id or channel.result is None:
        raise ValueError("A result channel for that owner is required.")
    if not await _admit(bot, owner_id, expected_username, timeout, result=True):
        return False

    try:
        reply = await channel.submit_approved_brief(channel.result[0])
    except PracticeAlreadyReserved:
        raise RuntimeError("Preview readback was already consumed.") from None

    if reply != "Private preview. " + channel.result[1]:
        raise RuntimeError("Could not verify the retained result.")

    return await _reply(bot, owner_id, reply)


async def run_approved_build(
    bot: Bot, *, owner_id: int, expected_username: str, channel: socket.socket,
    plan_sha256: str, timeout: float = 60.0,
) -> bool:
    """Request the supervisor's one preselected offline build. No free-form inputs.

    The trusted operator binds this dedicated bot session to a preconnected
    supervisor and an independently reviewed plan. Only its pin crosses the
    stream. The protected reply acknowledges reservation, never completion.
    The session consumes the stream, including on timeout or uncertain delivery.
    """
    with channel:
        if timeout > 900:
            raise ValueError("Build admission is limited to 15 minutes.")
        if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_STREAM:
            raise ValueError("A private operator stream is required.")
        channel.getpeername()
        if type(plan_sha256) is not str or not re.fullmatch("[0-9a-f]{64}", plan_sha256):
            raise ValueError("A reviewed plan pin is required.")
        if not await _admit(bot, owner_id, expected_username, timeout, result=False):
            return False

        if await _reserve_build(channel, plan_sha256) != "accepted":
            raise RuntimeError("Build reservation unconfirmed. Do not retry.")

    return await _reply(bot, owner_id, _RESERVED)


_RESERVED = "Private build reserved. Review required before publication."


async def _reserve_build(channel, plan_sha256) -> Literal["accepted", "held"]:
    """Spend an already admitted private stream. Never retry ambiguous delivery."""
    channel.setblocking(False)
    loop = asyncio.get_running_loop()
    pin = plan_sha256.encode("ascii") + b"\n"
    expected = b"accepted " + pin
    response = bytearray()
    try:
        async with asyncio.timeout(10):
            await loop.sock_sendall(channel, b"build " + pin)
            channel.shutdown(socket.SHUT_WR)
            while len(response) <= len(expected):
                part = await loop.sock_recv(channel, len(expected) + 1 - len(response))
                if not part:
                    break
                response.extend(part)
    except (OSError, TimeoutError):
        raise RuntimeError("Build reservation unconfirmed. Do not retry.") from None
    if response == expected:
        return "accepted"
    if response == b"held " + pin:
        return "held"
    if response == b"reserved " + pin:
        raise RuntimeError("Build already reserved.")
    raise RuntimeError("Build reservation unconfirmed. Do not retry.")
