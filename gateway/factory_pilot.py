"""Owner-only admission and bounded brief. No execution or registration."""


def admits_private_build(event, *, owner_id: int | None, authorized: bool) -> bool:
    """Require normal gateway authorization AND a direct owner command.

    owner_id must come from trusted operator policy. The sole command selects
    a separately approved brief. No message text is forwarded to a worker.
    """
    if authorized is not True or type(owner_id) is not int or owner_id <= 0:
        return False
    raw = getattr(event, "raw_message", None)
    sender = getattr(raw, "from_user", None)
    chat = getattr(raw, "chat", None)
    source = getattr(event, "source", None)
    return (
        getattr(event, "internal", False) is False
        and getattr(getattr(event, "message_type", None), "value", None) == "command"
        and getattr(getattr(source, "platform", None), "value", None) == "telegram"
        and getattr(source, "chat_type", None) == "dm"
        and getattr(source, "user_id", None) == getattr(source, "chat_id", None) == str(owner_id)
        and getattr(chat, "type", None) == "private"
        and getattr(sender, "is_bot", None) is False
        and getattr(sender, "id", None) == getattr(chat, "id", None) == owner_id
        and getattr(raw, "sender_chat", None) is None
        and getattr(raw, "forward_origin", None) is None
        and getattr(raw, "via_bot", None) is None
        and getattr(raw, "edit_date", None) is None
        and getattr(raw, "reply_to_message", None) is None
        and getattr(raw, "text", None) == getattr(event, "text", None) == "/factory_preview"
    )


def practice_brief() -> bytes:
    """Single reviewed synthetic brief; never consume Telegram content."""
    from pathlib import Path
    from hashlib import sha256

    raw = (Path(__file__).parent / "assets" / "factory" / "practice-points.json").read_bytes()
    if sha256(raw).hexdigest() != "bc638de0f1386112e9bc94c0dd41a60e2ac8a3641413e0e98931e288ac86c726":
        raise ValueError("unexpected practice brief")
    return raw


class PracticeAlreadyReserved(Exception):
    """One-shot runner has already accepted a request, even if it failed."""


class ReviewChannel:
    """One request on an operator-supplied private stream; no listener or shell."""

    def __init__(self, owner_id, channel):
        import socket
        if type(owner_id) is not int or owner_id <= 0:
            raise ValueError("operator owner required")
        if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_STREAM:
            raise ValueError("expected a connected local stream")
        channel.getpeername()
        channel.setblocking(False)
        self.owner_id = owner_id
        self._channel = channel

    async def submit_approved_brief(self, brief):
        import asyncio
        import hashlib

        if brief != practice_brief():
            raise ValueError("unexpected brief")
        channel, self._channel = self._channel, None
        if channel is None:
            raise PracticeAlreadyReserved()
        pin = hashlib.sha256(brief).hexdigest().encode("ascii")

        async def exchange():
            loop = asyncio.get_running_loop()
            await loop.sock_sendall(channel, brief)
            channel.shutdown(1)
            reply = bytearray()
            while len(reply) <= 256:
                chunk = await loop.sock_recv(channel, 257 - len(reply))
                if not chunk:
                    return bytes(reply)
                reply.extend(chunk)
            return None

        try:
            reply = await asyncio.wait_for(exchange(), timeout=10)
            assessment = b"02f6e7ca0e05a86ca2c9eca8d7d1f28da416f2fa717ef7d44dcc2d19c433054c"
            if reply == b"staged " + assessment + b"\n":
                return "Quick Recall scoring page retained privately. Review required. Nothing published."
            if reply == b"timeout " + assessment + b"\n":
                return "Preview review timed out. Nothing published. No automatic retry."
            if reply == b"reserved " + assessment + b"\n":
                raise PracticeAlreadyReserved()
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            channel.close()
        return "Could not confirm the practice build. Review the retained evidence. No automatic retry."
