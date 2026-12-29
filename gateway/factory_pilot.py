"""Owner-only admission and bounded brief. No execution or registration."""


PREVIEW_READ_REQUESTS = ("/factory_preview", "/factory_preview result", "/factory_preview result.")


def is_review_preference(text) -> bool:
    """Only these exact owner commands may reach the review witness."""
    import re

    return isinstance(text, str) and re.fullmatch(
        r"/factory_preview (lesson|(?:prioritize|rollback) [0-9a-f]{32})", text
    ) is not None


def is_preview_feedback(text) -> bool:
    """A short change request for human review only, never a build command."""
    import re

    return isinstance(text, str) and (
        text == "/factory_preview feedback" or (
            re.fullmatch(r"/factory_preview feedback [A-Za-z][A-Za-z0-9 ,.'!?()-]{0,239}", text) is not None
            and not text.endswith(" ")
        )
    )


def direct_owner_message(raw, owner_id: int) -> bool:
    """Verify the private sender envelope only. This never authorizes an action."""
    sender = getattr(raw, "from_user", None)
    chat = getattr(raw, "chat", None)
    return (
        getattr(chat, "type", None) == "private"
        and getattr(sender, "is_bot", None) is False
        and getattr(sender, "id", None) == getattr(chat, "id", None) == owner_id
        and getattr(raw, "sender_chat", None) is None
        and getattr(raw, "forward_origin", None) is None
        and getattr(raw, "via_bot", None) is None
        and getattr(raw, "edit_date", None) is None
        and getattr(raw, "reply_to_message", None) is None
    )


def admits_private_build(
    event, *, owner_id: int | None, authorized: bool, result: bool = False, named_build: bool = False,
    feedback: bool = False,
) -> bool:
    """Require normal gateway authorization AND a direct owner command.

    owner_id must come from trusted operator policy. The build command selects
    a separately approved brief. No message text is forwarded to a worker.
    """
    if authorized is not True or type(owner_id) is not int or owner_id <= 0:
        return False
    modes = (result, named_build, feedback)
    if any(type(flag) is not bool for flag in modes) or sum(modes) > 1:
        return False
    command = "/factory_preview result" if result else "/factory_preview"
    if named_build:
        command = "/factory_preview build"
    if feedback:
        command = getattr(event, "text", None)
        if not is_preview_feedback(command):
            return False
    raw = getattr(event, "raw_message", None)
    source = getattr(event, "source", None)
    return (
        getattr(event, "internal", False) is False
        and getattr(getattr(event, "message_type", None), "value", None) == "command"
        and getattr(getattr(source, "platform", None), "value", None) == "telegram"
        and getattr(source, "chat_type", None) == "dm"
        and getattr(source, "user_id", None) == getattr(source, "chat_id", None) == str(owner_id)
        and direct_owner_message(raw, owner_id)
        and getattr(raw, "text", None) == getattr(event, "text", None) == command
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


def matches_private_result(brief_digest: bytes, url: str) -> bool:
    """Bind a retained destination to its reviewed brief without publishing either."""
    from hashlib import sha256

    return (
        type(brief_digest) is bytes and len(brief_digest) == 32
        and type(url) is str and url.isascii()
        and sha256(brief_digest + url.encode("ascii")).hexdigest()
        == "3dc7d3f3d011773641e581fa15ff2c0b3a81efa1676449b2260c60133ef75f32"
    )


class ReviewChannel:
    """One request on an operator-supplied private stream; no listener or shell."""

    def __init__(self, owner_id, channel, *, result: tuple[bytes, str] | None = None):
        import socket
        if type(owner_id) is not int or owner_id <= 0:
            raise ValueError("operator owner required")
        if result is not None:
            from hashlib import sha256

            if (type(result) is not tuple or len(result) != 2
                    or type(result[0]) is not bytes
                    or not matches_private_result(sha256(result[0]).digest(), result[1])):
                raise ValueError("unapproved private result")
        if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_STREAM:
            raise ValueError("expected a connected local stream")
        self._result = result
        channel.getpeername()
        channel.setblocking(False)
        self.owner_id = owner_id
        self._channel = channel

    @property
    def result(self):
        return self._result

    async def submit_approved_brief(self, brief):
        import asyncio
        import hashlib

        result = self._result
        if type(brief) is not bytes or brief != (result[0] if result else practice_brief()):
            raise ValueError("unexpected brief")
        channel, self._channel = self._channel, None
        if channel is None:
            raise PracticeAlreadyReserved()
        pin = hashlib.sha256(brief).hexdigest().encode("ascii")

        async def exchange():
            loop = asyncio.get_running_loop()
            await loop.sock_sendall(channel, b"result\n" + brief if result else brief)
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
            if result:
                # Only the provisioned address may leave the gateway. The reader
                # confirms both identities and never supplies a destination.
                url = result[1]
                digest = url.rsplit("/", 1)[1].encode("ascii")
                if reply == b"preview " + pin + b" " + digest + b"\n":
                    return "Private preview. " + url
                return "No verified preview available."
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
        if result:
            return "No verified preview available."
        return "Could not confirm the practice build. Review the retained evidence. No automatic retry."


def review_order_transition(shadow, current, action, approval=None):
    """Shared by the operator and the private menu. The caller authenticates the owner
    and independently reconstructs or pins the shadow. No worker permission is issued.
    """
    from hashlib import sha256
    import json

    def encode(row):
        return (json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()

    if not (shadow["phase"] == "shadow" and shadow["scope"] == "static_review_order"
            and shadow["state"] == "review_required" and type(shadow["eligible"]) is bool
            and shadow["live_dispatch_authorized"] is shadow["worker_guidance"] is False):
        raise ValueError("Invalid review scope")
    pin = sha256(encode(shadow)).hexdigest()
    active = dict(shadow, phase="active", approved_review_order_sha256=pin)
    withdrawn = dict(active, phase="rolled_back", restored_from=sha256(encode(active)).hexdigest())
    phase = current["phase"]
    expected = {"shadow": shadow, "active": active, "rolled_back": withdrawn}.get(phase)
    if encode(current) != encode(expected) or (phase != "shadow" and not shadow["eligible"]):
        raise ValueError("Invalid review history")
    if action == "status" and approval is None:
        return current
    if action == "promote" and phase == "shadow" and shadow["eligible"] and approval == pin:
        return active
    if action == "rollback" and phase == "active" and approval is None:
        return withdrawn
    raise ValueError("Review decision refused")
