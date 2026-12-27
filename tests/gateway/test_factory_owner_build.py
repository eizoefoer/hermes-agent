"""Offline acceptance coverage for one owner build and its durable reservation."""

import asyncio
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.factory_result_bot import _admits_message, run_approved_build
from hermes_cli.private_preview import deliver_planned_build


OWNER_ID = 42
BOT_USERNAME = "example_build_bot"


def _build_message(when, **changes):
    fields = dict(
        date=when,
        text="/factory_preview",
        chat=NS(type="private", id=OWNER_ID),
        from_user=NS(is_bot=False, id=OWNER_ID),
        entities=[NS(type="bot_command", offset=0, length=len("/factory_preview"))],
    )
    return NS(**(fields | changes))


def test_build_admits_only_a_fresh_exact_owner_dm():
    now = datetime.now(timezone.utc)
    ready = now - timedelta(seconds=1)
    assert _admits_message(_build_message(now), OWNER_ID, ready, result=False)
    assert not _admits_message(_build_message(ready), OWNER_ID, ready, result=False)
    for changes in (
        {"text": "/factory_preview result"},
        {"text": "/factory_preview "},
        {"text": f"/factory_preview@{BOT_USERNAME}"},
        {"entities": []},
        {"chat": NS(type="group", id=OWNER_ID)},
        {"from_user": NS(is_bot=False, id=7)},
        {"reply_to_message": NS()},
        {"forward_origin": NS()},
        {"edit_date": now},
    ):
        assert not _admits_message(_build_message(now, **changes), OWNER_ID, ready, result=False)


@pytest.fixture
def frozen_build(tmp_path):
    brief = b'{"task_id":"demo-count"}'
    source = "def count():\n    return 1\n"
    plan = {
        "state": "review_required",
        "workers": 2,
        "budget": {"generation": 2, "output_repair": 1},
        "live_dispatch_authorized": False,
        "arms": [
            {
                "slot": slot,
                "task_id": "demo-count",
                "path": path,
                "base": "a" * 40,
                "brief_sha256": sha256(brief).hexdigest(),
                "preview_sha256": "b" * 64,
                "source": source,
                "source_sha256": sha256(source.encode()).hexdigest(),
                "instruction": "Return a count.",
                "output_format": "function-v1",
                "state": "review_required",
                "live_dispatch_authorized": False,
            }
            for slot, path in [("left", "a.py"), ("right", "b.py")]
        ],
    }
    plan_bytes = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    state = tmp_path.resolve() / "state"
    state.mkdir(mode=0o700)
    return state, brief, plan_bytes, sha256(plan_bytes).hexdigest()


def _request(pin):
    return f"build {pin}\n".encode("ascii")


def _reply(kind, pin):
    return f"{kind} {pin}\n".encode("ascii")


def _owner_bot():
    async def get_updates(*, offset, limit, timeout, allowed_updates):
        assert (limit, timeout, allowed_updates) == (1, 5, ("message",))
        now = datetime.now(timezone.utc)
        if offset is None:
            return [NS(update_id=8, message=_build_message(now, text="/factory_preview result"))]
        assert offset == 9
        return [NS(update_id=9, message=_build_message(now))]

    return NS(
        get_me=AsyncMock(return_value=NS(is_bot=True, username=BOT_USERNAME)),
        get_webhook_info=AsyncMock(return_value=NS(url="")),
        get_updates=get_updates,
        send_message=AsyncMock(),
    )


def _run_bot(bot, channel, pin):
    return asyncio.run(
        run_approved_build(
            bot, owner_id=OWNER_ID, expected_username=BOT_USERNAME, channel=channel,
            plan_sha256=pin, timeout=3,
        )
    )


def _deliver_request(state, brief, plan, pin, build):
    client, peer = socket.socketpair()
    with client, peer:
        client.settimeout(5)
        peer.settimeout(5)
        client.sendall(_request(pin))
        client.shutdown(socket.SHUT_WR)
        delivered = deliver_planned_build(peer, state, brief=brief, plan=plan, plan_sha256=pin, build=build)
        with client.makefile("rb") as inbound:
            return delivered, inbound.read()


def test_owner_build_reserves_before_ack_and_runs_only_once(frozen_build, monkeypatch):
    state, brief, plan, pin = frozen_build
    reservation = state / sha256(brief).hexdigest()
    received = Event()
    bot = _owner_bot()

    async def send_message(*, chat_id, text, protect_content, link_preview_options):
        assert chat_id == OWNER_ID and protect_content is True
        assert text == "Private build reserved. Review required before publication."
        assert link_preview_options.is_disabled is True
        assert reservation.is_dir()
        received.set()
        return NS(chat=NS(type="private", id=chat_id), text=text, message_id=1, has_protected_content=True)

    def build_private(approved):
        assert approved == brief
        assert reservation.is_dir()
        assert received.wait(5), "The acknowledgement must reach the gateway before the build returns."

    build = Mock(side_effect=build_private)
    bot.send_message.side_effect = send_message
    monkeypatch.setattr("telegram.LinkPreviewOptions", NS)
    client, peer = socket.socketpair()
    with client, peer, ThreadPoolExecutor(max_workers=1) as executor:
        peer.settimeout(5)
        operation = executor.submit(
            deliver_planned_build, peer, state, brief=brief, plan=plan, plan_sha256=pin, build=build,
        )
        assert _run_bot(bot, client, pin) is True
        assert operation.result(timeout=5) is True

    bot.send_message.assert_awaited_once()
    assert _deliver_request(state, brief, plan, pin, build) == (False, _reply("reserved", pin))
    build.assert_called_once_with(brief)


@pytest.mark.parametrize("mismatch", ["brief", "plan-pin", "single-arm", "zero-repair"])
def test_invalid_frozen_inputs_fail_before_reservation(frozen_build, mismatch):
    state, brief, plan, pin = frozen_build
    if mismatch == "brief":
        brief += b"\n"
    elif mismatch == "plan-pin":
        plan += b"\n"
    else:
        incomplete = json.loads(plan)
        if mismatch == "single-arm":
            incomplete["arms"].pop()
        else:
            incomplete["budget"]["output_repair"] = 0
        plan = json.dumps(incomplete).encode()
        pin = sha256(plan).hexdigest()
    build = Mock()
    with pytest.raises(ValueError):
        _deliver_request(state, brief, plan, pin, build)
    assert list(state.iterdir()) == []
    build.assert_not_called()


def test_failed_build_still_consumes_reservation(frozen_build):
    state, brief, plan, pin = frozen_build
    build = Mock(side_effect=RuntimeError("simulated build failure"))
    with pytest.raises(RuntimeError, match="simulated build failure"):
        _deliver_request(state, brief, plan, pin, build)
    assert _deliver_request(state, brief, plan, pin, build) == (False, _reply("reserved", pin))
    build.assert_called_once_with(brief)


@pytest.mark.parametrize("ack_status, suffix", [("reserved", b""), ("accepted", b"extra")])
def test_gateway_never_replies_to_duplicate_or_malformed_ack(ack_status, suffix):
    pin = "a" * 64
    bot = _owner_bot()

    def respond(peer):
        with peer:
            peer.settimeout(5)
            with peer.makefile("rb") as inbound:
                assert inbound.read() == _request(pin)
            peer.sendall(_reply(ack_status, pin) + suffix)

    client, peer = socket.socketpair()
    with client, peer, ThreadPoolExecutor(max_workers=1) as executor:
        operation = executor.submit(respond, peer)
        with pytest.raises(RuntimeError):
            _run_bot(bot, client, pin)
        operation.result(timeout=5)
    bot.send_message.assert_not_awaited()


def test_lost_reply_does_not_strand_or_repeat_a_reserved_build(frozen_build):
    state, brief, plan, pin = frozen_build
    client, peer = socket.socketpair()
    build = Mock()
    with client:
        client.sendall(_request(pin))
        client.shutdown(socket.SHUT_WR)
    with peer, pytest.raises(OSError):
        deliver_planned_build(peer, state, brief=brief, plan=plan, plan_sha256=pin, build=build)
    assert _deliver_request(state, brief, plan, pin, build) == (False, _reply("reserved", pin))
    build.assert_called_once_with(brief)
