"""The extension must not send via a command string or a session snapshot alone."""
import asyncio
import hashlib
import json
import logging
import os
import socket
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import factory_owner_preview as plugin
from gateway import factory_result_bot as result_bot


class Source(NS):
    pass


@pytest.mark.asyncio
async def test_operator_plugin_dispatches_native_owner_commands(monkeypatch, tmp_path):
    import telegram

    from gateway import pairing
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.hooks import HookRegistry
    from gateway.platforms.telegram import TelegramAdapter
    from gateway.run import GatewayRunner
    from gateway.session import SessionStore
    from hermes_cli import plugins
    from hermes_cli.profiles import get_active_profile_name

    home = tmp_path / ".hermes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42,43")
    monkeypatch.delenv("HERMES_ENABLE_PROJECT_PLUGINS", raising=False)
    assert get_active_profile_name() == "default"
    plugin_dir = home / "plugins" / "factory-owner-preview"
    plugin_dir.mkdir(parents=True)
    (home / "config.yaml").write_text("plugins:\n  enabled: [factory-owner-preview]\n", encoding="utf-8")
    manifest = Path(plugin.__file__).with_suffix(".yaml")
    (plugin_dir / "plugin.yaml").write_bytes(manifest.read_bytes())
    (plugin_dir / "__init__.py").write_text(
        "from gateway.factory_owner_preview import register\n", encoding="utf-8",
    )
    url = "https://fixture.invalid/private-receipt"
    reserve = AsyncMock(return_value="accepted")
    monkeypatch.setattr(plugin, "_read_result", lambda: (42, 56, url))
    monkeypatch.setattr(plugin, "_request_build", reserve)
    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    review = Mock(return_value="Review status")
    monkeypatch.setattr(plugin, "_lesson_binding", lambda: ("sealed", {}))
    monkeypatch.setattr(plugin, "_validated_result", lambda *, released: (42, 56, url, "a" * 64))
    monkeypatch.setattr(plugin, "_lesson_reply", review)
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, "_plugin_manager", manager)
    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", lambda: tmp_path / "no-bundled-plugins")
    monkeypatch.setattr(manager, "_scan_entry_points", lambda: [])
    manager.discover_and_load()
    installed = next(item for item in manager.list_plugins() if item["name"] == "factory-owner-preview")
    assert installed["source"] == "user" and installed["enabled"], installed["error"]

    async def send_message(**kwargs):
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=99,
                  has_protected_content=kwargs["protect_content"])

    platform_config = PlatformConfig(enabled=True)
    adapter = TelegramAdapter(platform_config)
    bot = NS(id=56, username="fixture_bot", _LOGGER=NS(isEnabledFor=lambda level: False),
             send_message=AsyncMock(side_effect=send_message), get_updates=AsyncMock())
    adapter._bot = bot
    adapter._app = NS(bot=bot)
    context = NS(application=adapter._app, bot=bot)

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: platform_config}, unauthorized_dm_behavior="ignore",
    )
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = SessionStore(home / "sessions", runner.config)
    monkeypatch.setattr(pairing, "PAIRING_DIR", home / "pairing")
    runner.pairing_store = pairing.PairingStore()
    runner.hooks = HookRegistry()
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._queue_or_replace_pending_event = Mock()
    runner._handle_message_with_agent = AsyncMock(side_effect=AssertionError("unexpected agent turn"))
    command_hook = Mock(return_value=None)
    runner.hooks._handlers["command:factory_preview"] = [command_hook]
    adapter.set_message_handler(runner._handle_message)
    adapter.set_busy_session_handler(runner._handle_active_session_busy_message)

    def update(action, number, *, sender=42, raw_bot=bot):
        message = NS(
            text=f"/factory_preview {action}", message_id=number, date=datetime.now(timezone.utc),
            chat=NS(type="private", id=sender, title=None),
            from_user=NS(id=sender, full_name="Fixture user", is_bot=False),
            message_thread_id=None, reply_to_message=None, business_connection_id=None,
            entities=[NS(type="bot_command", offset=0, length=len("/factory_preview"))],
            get_bot=lambda: raw_bot,
        )
        return NS(message=message, effective_message=message, update_id=number)

    with monkeypatch.context() as direct:
        direct.setattr(adapter, "handle_message", runner._handle_message)
        # A non-default profile cannot use the ordinary extension, but the
        # separately provisioned pilot must still reach its own access checks.
        with monkeypatch.context() as custom:
            custom.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "custom")
            await adapter._handle_command(update("result", 5), context)
            pilot = NS(owner_id=42, result=(b"fixed", url), submit_approved_brief=AsyncMock(return_value=None))
            custom.setattr(runner, "_private_factory_pilot", pilot, raising=False)
            await adapter._handle_command(update("result", 6), context)
            pilot.submit_approved_brief.assert_awaited_once_with(b"fixed")
            bot.send_message.assert_not_awaited()
        await adapter._handle_command(update("lesson", 1, sender=43), context)
        await adapter._handle_command(update("prioritize invalid", 2), context)
        review.assert_not_called()
        for mid, action in enumerate(("lesson", "prioritize " + "a" * 32, "rollback " + "b" * 32), 3):
            await adapter._handle_command(update(action, mid), context)
            review.assert_called_once_with(("sealed", {}), action)
            assert _protected_reply(bot.send_message) == "Review status"
            review.reset_mock()
            bot.send_message.reset_mock()
        command_hook.reset_mock()
        result = update("result", 7)
        await adapter._handle_command(result, context)
        assert _protected_reply(bot.send_message) == f"Private preview. {url}"
        event_type, details = command_hook.call_args.args
        assert event_type == "command:factory_preview" and details["args"] == "result"

        await adapter._handle_command(result, context)
        await adapter._handle_command(update("build", 8, sender=43), context)
        await adapter._handle_command(update("build", 9, raw_bot=NS(id=56)), context)
        platform_config.extra["allow_admin_from"] = ["43"]
        command_hook.reset_mock()
        await adapter._handle_command(update("build", 10), context)
        command_hook.assert_not_called()
        platform_config.extra["allow_admin_from"] = ["42"]
        command_hook.return_value = {"decision": "deny"}
        await adapter._handle_command(update("build", 11), context)
        command_hook.assert_called_once()
        command_hook.return_value = None
        reserve.assert_not_awaited()
        assert _protected_reply(bot.send_message) == f"Private preview. {url}"

        build = update("build", 12)
        await adapter._handle_command(build, context)
        await adapter._handle_command(build, context)
        reserve.assert_awaited_once_with(build.message.date.timestamp())
        assert bot.send_message.await_count == 2
        assert bot.send_message.await_args.kwargs["text"] == (
            "Private build reserved. Review required before publication."
        )

    key = runner._session_key_for_source(adapter.build_source("42", user_id="42"))
    busy = NS(interrupt=Mock())
    runner._running_agents[key] = busy
    guard = adapter._active_sessions[key] = asyncio.Event()
    await adapter._handle_command(update("build", 13), context)
    assert not adapter._pending_messages and not guard.is_set()
    busy.interrupt.assert_not_called()
    runner._queue_or_replace_pending_event.assert_not_called()
    runner._handle_message_with_agent.assert_not_awaited()
    reserve.assert_awaited_once()
    assert bot.send_message.await_count == 2
    bot.get_updates.assert_not_called()


def _registered_preview(action, *, released=False):
    ctx = NS(register_rpc=Mock()) if released else NS()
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


@pytest.fixture
def reviewed_return_fixture(monkeypatch, tmp_path, request):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    import telegram
    import telegram.error

    from gateway.config import Platform
    from hermes_cli import profiles

    follow_up = getattr(request, "param", True)
    home = tmp_path.resolve()
    home.chmod(0o700)
    entry = home / "plugins" / "factory-owner-preview" / "__init__.py"
    entry.parent.mkdir(parents=True, mode=0o700)
    entry.touch()
    monkeypatch.setattr(plugin, "__file__", str(entry))
    monkeypatch.setattr(plugin, "matches_private_result", Mock(return_value=False))
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    monkeypatch.setattr(telegram.error, "TelegramError", RuntimeError)

    def write_private(path, raw, mode=0o400):
        path.unlink(missing_ok=True)
        path.write_bytes(raw)
        path.chmod(mode)

    def document(**values):
        return (json.dumps(values, sort_keys=True) + "\n").encode("ascii")

    prior_brief = "a" * 64
    current_brief = "b" * 64
    first_url = "https://fixture.invalid/original-preview"
    follow_up_url = "https://fixture.invalid/follow-up-preview"
    first_policy = document(owner_id=42, bot_id=56, url=first_url, brief_sha256=prior_brief)
    follow_up_policy = document(owner_id=42, bot_id=56, url=follow_up_url, brief_sha256=current_brief)
    prior_draft = document(brief_sha256=prior_brief, request="Increase label size.",
                           state="review_required", live_dispatch_authorized=False)
    current_draft = document(brief_sha256=current_brief, request="Show the selected interval.",
                             state="review_required", live_dispatch_authorized=False)
    first_return = hashlib.sha256(first_policy + b"\0" + prior_draft).hexdigest()
    follow_up_return = hashlib.sha256(follow_up_policy + b"\0" + current_draft).hexdigest()
    history_pin = hashlib.sha256(follow_up_policy + b"\0" + prior_draft).hexdigest()
    prior_ready = hashlib.sha256(b"synthetic first attempt").hexdigest().encode("ascii") + b"\n"
    monkeypatch.setattr(plugin, "_FIRST_RESULT", hashlib.sha256(first_policy).hexdigest())
    monkeypatch.setattr(plugin, "_FOLLOW_UP_RESULT", hashlib.sha256(follow_up_policy).hexdigest())
    monkeypatch.setattr(plugin, "_FIRST_READY", hashlib.sha256(follow_up_policy + b"\0" + prior_ready).hexdigest())
    monkeypatch.setattr(plugin, "_FIRST_RETURN", first_return)
    monkeypatch.setattr(plugin, "_FOLLOW_UP_RETURN", follow_up_return)
    monkeypatch.setattr(plugin, "_FOLLOW_UP_HISTORY", history_pin)

    policy = entry.with_name("result.json")
    feedback = home / "factory-feedback"
    returns = home / "factory-return"
    feedback.mkdir(mode=0o700)
    returns.mkdir(mode=0o700)
    prior = feedback / (prior_brief + ".json")
    current = feedback / (current_brief + ".json")
    write_private(prior, prior_draft, 0o600)
    write_private(policy, follow_up_policy if follow_up else first_policy)
    expected = follow_up_return if follow_up else first_return
    historical = {}
    if follow_up:
        write_private(current, current_draft, 0o600)
        historical = {
            returns / (first_return + ".ready"): prior_ready,
            returns / (first_return + ".spent"): (first_return + "\n").encode("ascii"),
            returns / (first_return + ".confirmed"): (first_return + "\n").encode("ascii"),
        }
        for path, raw in historical.items():
            write_private(path, raw)

    attempt = "c" * 64
    runtime = {"state": "ready", "instance_id": "fixture-runtime", "authority_epoch": 7}
    stamp = hashlib.sha256(f"{attempt}:{os.getpid()}:fixture-runtime:7".encode("ascii")).hexdigest()
    write_private(returns / (expected + ".ready"), (stamp + "\n").encode("ascii"))
    spent = returns / (expected + ".spent")
    confirmed = returns / (expected + ".confirmed")
    marker = (expected + "\n").encode("ascii")

    async def send_message(**kwargs):
        assert spent.read_bytes() == marker
        assert not confirmed.exists()
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=9,
                  has_protected_content=kwargs["protect_content"])

    bot = NS(id=56, _LOGGER=NS(isEnabledFor=lambda level: False),
             send_message=AsyncMock(side_effect=send_message))
    adapter = NS(_bot=bot)
    runner = NS(_draining=False, session_runtime_descriptor=runtime)

    async def dispatch(active, send, unavailable):
        assert active is runner
        return await send()

    def live_adapter(platform, recipient):
        assert (platform, recipient) == (Platform.TELEGRAM, "42")
        return runner, adapter

    # Only the native gateway supplies these RPC transport modules. Stub that
    # boundary while using the real plugin registration and reply validation.
    outbound = ModuleType("gateway.outbound")
    outbound.__path__ = []
    send_module = ModuleType("gateway.outbound.send")
    send_module._dispatch_on_gateway_loop = dispatch
    senders_module = ModuleType("gateway.outbound.senders")
    senders_module._live_adapter = live_adapter
    for module in (outbound, send_module, senders_module):
        monkeypatch.setitem(sys.modules, module.__name__, module)

    ctx = NS(register_command=Mock(return_value=True), register_hook=Mock(), register_rpc=Mock())
    plugin.register(ctx)
    ctx.register_rpc.assert_called_once()
    name, deliver = ctx.register_rpc.call_args.args
    assert name == "deliver_reviewed"
    bot.send_message.assert_not_awaited()

    async def deliver_once():
        runner._gateway_loop = asyncio.get_running_loop()
        return await deliver({"attempt": attempt})

    return NS(deliver=deliver_once, send=bot.send_message, spent=spent, confirmed=confirmed,
              marker=marker, historical=historical, prior=prior, current=current, policy=policy,
              prior_ready=returns / (first_return + ".ready"),
              prior_confirmed=returns / (first_return + ".confirmed"),
              destination=follow_up_url if follow_up else first_url, write_private=write_private)


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed_return_fixture", [True, False], indirect=True,
                         ids=["two-draft-follow-up", "original-one-draft"])
async def test_reviewed_return_delivers_once(reviewed_return_fixture):
    preview = reviewed_return_fixture
    assert await preview.deliver() == {"confirmed": True}
    assert await preview.deliver() == {"confirmed": False}
    assert _protected_reply(preview.send) == f"Private preview. {preview.destination}"
    assert preview.spent.read_bytes() == preview.confirmed.read_bytes() == preview.marker
    assert {path: path.read_bytes() for path in preview.historical} == preview.historical


@pytest.mark.asyncio
@pytest.mark.parametrize("path,replacement", [
    pytest.param("prior", None, id="missing-prior-draft"),
    pytest.param("current", None, id="missing-current-draft"),
    pytest.param("prior", b"{}\n", id="changed-prior-draft"),
    pytest.param("current", b"{}\n", id="changed-current-draft"),
    pytest.param("prior_ready", b"0" * 64 + b"\n", id="changed-prior-readiness"),
    pytest.param("prior_confirmed", None, id="missing-prior-confirmation"),
    pytest.param("prior_confirmed", b"0" * 64 + b"\n", id="changed-prior-confirmation"),
    pytest.param("policy", b"{}\n", id="changed-policy"),
])
async def test_follow_up_return_refuses_changed_evidence(reviewed_return_fixture, path, replacement):
    preview = reviewed_return_fixture
    target = getattr(preview, path)
    if replacement is None:
        target.unlink()
    else:
        preview.write_private(target, replacement, stat.S_IMODE(target.stat().st_mode))

    assert await preview.deliver() == {"confirmed": False}
    preview.send.assert_not_awaited()
    assert not preview.spent.exists() and not preview.confirmed.exists()


@pytest.mark.asyncio
async def test_follow_up_return_keeps_unconfirmed_attempt_spent(reviewed_return_fixture):
    preview = reviewed_return_fixture
    preview.send.side_effect = OSError("fixture transport did not acknowledge the request")
    assert await preview.deliver() == {"confirmed": False}
    assert await preview.deliver() == {"confirmed": False}
    preview.send.assert_awaited_once()
    assert preview.spent.read_bytes() == preview.marker
    assert not preview.confirmed.exists()
    assert {path: path.read_bytes() for path in preview.historical} == preview.historical


@pytest.mark.asyncio
async def test_owner_menu_binds_private_review_and_omits_drift(monkeypatch, tmp_path):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    import telegram

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    monkeypatch.setattr(plugin, "__file__", str(tmp_path / "__init__.py"))
    monkeypatch.setattr(plugin, "_validated_result", lambda *, released: (42, 56, "fixture", "a" * 64))
    policy = tmp_path / "result.json"
    policy.write_bytes(b"fixture")
    policy.chmod(0o400)
    path = tmp_path / "review.json"
    record = dict(result_sha256=hashlib.sha256(policy.read_bytes()).hexdigest(),
                  status_sha256="f" * 64, rejections=[3, 1], matched_cases=16,
                  lesson="inline-restricted-arithmetic", selection="rolled_back")

    def write(**changes):
        path.unlink(missing_ok=True)
        path.write_text(json.dumps(dict(record, **changes), sort_keys=True) + "\n", encoding="ascii")
        path.chmod(0o400)

    write()
    bindings, bot, event = _registered_preview("", released=True)
    bot.send_message = AsyncMock(side_effect=lambda **kw: NS(
        chat=NS(type="private", id=42), text=kw["text"], message_id=80, has_protected_content=True))

    async def menu(number):
        event.text = event.raw_message.text = "/factory_preview"
        event.raw_message.message_id = number
        event.message_id = event.source.message_id = str(number)
        bindings["observe"](event=event)
        await bindings["command"]("", source=event.source, platform="telegram")

    event.source.chat_id = "43"
    await menu(7)
    bot.send_message.assert_not_awaited()
    event.source.chat_id = "42"
    await menu(8)
    await menu(8)
    text = _protected_reply(bot.send_message)
    assert "3 and 1 source issues" in text and "matched all 16 cases" in text
    assert "withdrawn" in text and record["status_sha256"] not in text
    bot.send_message.reset_mock()
    write(matched_cases=17)
    await menu(9)
    plain = _protected_reply(bot.send_message)
    assert "Private preview. fixture" in plain and "Review:" not in plain
    for invalid in (dict(result_sha256="0" * 64), dict(rejections=[True, 1]),
                    dict(selection="active"), dict(extra="private")):
        write(**invalid)
        assert plugin._owner_review() is None
    path.unlink()
    assert plugin._owner_review() is None


@pytest.mark.asyncio
async def test_owner_menu_comparison_outcome_is_private_and_bound(monkeypatch, tmp_path):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    import telegram

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    monkeypatch.setattr(plugin, "__file__", str(tmp_path / "__init__.py"))
    monkeypatch.setattr(plugin, "_validated_result", lambda *, released: (42, 56, "fixture", "a" * 64))
    policy = tmp_path / "result.json"
    policy.write_bytes(b"fixture")
    policy.chmod(0o400)
    path = tmp_path / "review.json"
    record = dict(result_sha256=hashlib.sha256(policy.read_bytes()).hexdigest(),
                  status_sha256="f" * 64, source_admissions=[1, 2], browser_cases=128,
                  guided=False, selection="rolled_back")

    def write(row):
        path.unlink(missing_ok=True)
        path.write_text(json.dumps(row, sort_keys=True) + "\n", encoding="ascii")
        path.chmod(0o400)

    write(record)
    bindings, bot, event = _registered_preview("", released=True)
    bot.send_message = AsyncMock(side_effect=lambda **kw: NS(
        chat=NS(type="private", id=42), text=kw["text"], message_id=80, has_protected_content=True))

    async def menu(number):
        event.text = event.raw_message.text = "/factory_preview"
        event.raw_message.message_id = number
        event.message_id = event.source.message_id = str(number)
        bindings["observe"](event=event)
        await bindings["command"]("", source=event.source, platform="telegram")

    event.source.chat_id = "43"
    await menu(7)
    bot.send_message.assert_not_awaited()
    event.source.chat_id = "42"
    await menu(8)
    text = _protected_reply(bot.send_message)
    assert all(value in text for value in ("2/2 this build", "1/2 earlier", "128"))
    assert "browser" in text.lower()
    assert not any(claim in text.lower() for claim in ("hint applied", "hints applied", "caused", "because"))
    assert all(secret not in text for secret in (record["result_sha256"], record["status_sha256"],
                                                   "source_admissions", "browser_cases"))

    for changes in (
        {"result_sha256": "0" * 64}, {"status_sha256": "not-a-digest"},
        {"source_admissions": [True, 2]}, {"source_admissions": [1, 3]},
        {"source_admissions": [1, 2, 2]}, {"source_admissions": [-1, 1]}, {"browser_cases": True},
        {"browser_cases": 0}, {"browser_cases": 100001},
        {"guided": 0}, {"guided": True}, {"selection": "active"},
        {"rejections": [3, 1]},
    ):
        write(dict(record, **changes))
        assert plugin._owner_review() is None
    missing = dict(record)
    del missing["guided"]
    write(missing)
    assert plugin._owner_review() is None

    path.unlink()
    path.write_bytes(b"[" * 1024)
    path.chmod(0o400)
    assert plugin._owner_review() is None
    write(dict(record, browser_cases=129))
    bot.send_message.reset_mock()
    await menu(9)
    plain = _protected_reply(bot.send_message)
    assert "Private preview. fixture" in plain and "first source review" not in plain
    write(record)
    policy.chmod(0o600)
    policy.write_bytes(b"different fixture")
    policy.chmod(0o400)
    assert plugin._owner_review() is None


@pytest.fixture
def owner_feedback_preview(monkeypatch, tmp_path, caplog):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    import telegram

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    plugin_dir = tmp_path / "plugins" / "factory-owner-preview"
    plugin_dir.mkdir(parents=True, mode=0o700)
    plugin_dir.chmod(0o700)
    monkeypatch.setattr(plugin, "__file__", str(plugin_dir / "__init__.py"))
    brief_sha256 = "a" * 64
    receipt = plugin_dir / "result.json"
    receipt.write_text(json.dumps({
        "owner_id": 42, "bot_id": 56, "brief_sha256": brief_sha256, "url": "fixture",
    }), encoding="utf-8")
    receipt.chmod(0o600)
    monkeypatch.setattr(
        plugin, "matches_private_result",
        lambda digest, url: (digest, url) == (bytes.fromhex(brief_sha256), "fixture"),
    )
    reserve = AsyncMock(side_effect=AssertionError("feedback attempted to request a build"))
    monkeypatch.setattr(plugin, "_request_build", reserve)
    bindings, bot, event = _registered_preview("feedback")

    async def send_message(**kwargs):
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=99,
                  has_protected_content=kwargs["protect_content"])

    bot.send_message = AsyncMock(side_effect=send_message)

    def set_message(action, number):
        event.text = event.raw_message.text = f"/factory_preview {action}"
        event.message_id = event.source.message_id = str(number)
        event.raw_message.message_id = number

    def observe():
        bindings["observe"](event=event)

    async def dispatch(action, source=event.source):
        assert await bindings["command"](action, source=source, platform="telegram") is None

    with caplog.at_level(logging.INFO, logger=plugin.__name__):
        yield NS(
            event=event, set_message=set_message, observe=observe, dispatch=dispatch,
            send=bot.send_message, path=tmp_path / "factory-feedback" / f"{brief_sha256}.json",
            brief_sha256=brief_sha256,
        )
    reserve.assert_not_called()
    for call in bot.send_message.await_args_list:
        assert call.kwargs["chat_id"] == 42
        assert call.kwargs["protect_content"] is True
        assert call.kwargs["link_preview_options"].is_disabled is True


@pytest.mark.asyncio
async def test_owner_feedback_help_and_review_only_receipt(owner_feedback_preview, caplog):
    preview = owner_feedback_preview
    await preview.dispatch("feedback")
    preview.send.assert_not_awaited()
    preview.observe()
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()
    await preview.dispatch("feedback")
    assert "/factory_preview feedback" in _protected_reply(preview.send)
    assert not preview.path.parent.exists()

    request = "Add a reset button."
    action = f"feedback {request}"
    preview.send.reset_mock()
    preview.set_message(action, 8)
    await preview.dispatch(action)
    preview.observe()
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()
    await preview.dispatch(action)
    reply = _protected_reply(preview.send).casefold()
    assert "saved" in reply and "review" in reply

    path = preview.path
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    info = path.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    original = path.read_bytes()
    record = json.loads(original)
    assert record["brief_sha256"] == preview.brief_sha256
    assert record["request"] == request
    assert record["state"] == "review_required"
    assert record["live_dispatch_authorized"] is False

    replacement = "Move the reset button."
    for number, duplicate in enumerate((action, f"feedback {replacement}"), start=9):
        preview.set_message(duplicate, number)
        preview.observe()
        await preview.dispatch(duplicate)
        assert path.read_bytes() == original
        current = path.stat()
        assert (current.st_ino, current.st_mtime_ns) == (info.st_ino, info.st_mtime_ns)
    assert list(path.parent.iterdir()) == [path]
    for private in (request, replacement, preview.brief_sha256, str(path)):
        assert private.casefold() not in caplog.text.casefold()
        assert all(private.casefold() not in call.kwargs["text"].casefold()
                   for call in preview.send.await_args_list)


@pytest.mark.asyncio
async def test_owner_feedback_witness_only_authorizes_its_message(owner_feedback_preview):
    preview = owner_feedback_preview
    action = "feedback Add a reset button."
    preview.set_message("result", 7)
    preview.observe()
    await preview.dispatch(action)
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()

    preview.set_message(action, 8)
    preview.observe()
    await preview.dispatch(action, source=Source(**vars(preview.event.source)))
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()
    await preview.dispatch("feedback Move the reset button.")
    await preview.dispatch(action)
    preview.observe()
    await preview.dispatch(action)
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()

    preview.set_message(action, 9)
    preview.observe()
    await preview.dispatch(action)
    assert preview.path.is_file()
    _protected_reply(preview.send)

    # Simulate review removing the pending record. The same update must still be spent.
    preview.path.unlink()
    preview.observe()
    await preview.dispatch(action)
    assert not preview.path.exists()
    preview.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_sender", ["non-owner", "wrong bot", "forged raw text", "relay"])
async def test_owner_feedback_requires_direct_owner_transport(owner_feedback_preview, invalid_sender):
    preview = owner_feedback_preview
    action = "feedback Add a reset button."
    preview.set_message(action, 7)
    event = preview.event
    if invalid_sender == "non-owner":
        event.source.user_id = event.source.chat_id = "43"
        event.raw_message.from_user.id = event.raw_message.chat.id = 43
    elif invalid_sender == "wrong bot":
        event.raw_message.get_bot = lambda: NS(id=56)
    elif invalid_sender == "forged raw text":
        event.raw_message.text = "/factory_preview feedback Move the reset button."
    else:
        event.source.delivered_via_upstream_relay = True

    preview.observe()
    await preview.dispatch(action)
    preview.send.assert_not_awaited()
    assert not preview.path.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    pytest.param("\nSecond line.", id="multiline"),
    pytest.param("x" * 4096, id="overlong"),
])
async def test_owner_feedback_rejects_invalid_request(owner_feedback_preview, suffix, caplog):
    preview = owner_feedback_preview
    request_prefix = "Add a reset button."
    action = f"feedback {request_prefix}{suffix}"
    preview.set_message(action, 7)
    preview.observe()
    await preview.dispatch(action)
    assert not preview.path.exists()
    assert request_prefix.casefold() not in caplog.text.casefold()
    assert all(request_prefix.casefold() not in call.kwargs["text"].casefold()
               for call in preview.send.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("linked_node", ["directory", "receipt"])
async def test_owner_feedback_does_not_follow_symlinks(owner_feedback_preview, tmp_path, linked_node):
    preview = owner_feedback_preview
    target = tmp_path / "elsewhere"
    if linked_node == "directory":
        target.mkdir(mode=0o700)
        link = preview.path.parent
        link.symlink_to(target, target_is_directory=True)
    else:
        preview.path.parent.mkdir(mode=0o700)
        link = preview.path
        link.symlink_to(target)

    action = "feedback Add a reset button."
    preview.set_message(action, 7)
    preview.observe()
    await preview.dispatch(action)
    assert link.is_symlink()
    assert link.readlink() == target
    if linked_node == "directory":
        assert not list(target.iterdir())
    else:
        assert not target.exists()
    assert all("saved" not in call.kwargs["text"].casefold()
               for call in preview.send.await_args_list)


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


def test_review_order_transition_requires_pin_and_preserves_terminal_rollback():
    from gateway.factory_pilot import review_order_transition

    def digest(value):
        raw = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
        return hashlib.sha256(raw).hexdigest()

    origin = dict(scope_sha256='a' * 64, receipt_sha256='b' * 64,
                  plan_sha256='c' * 64, brief_sha256='d' * 64,
                  findings={'left': {'function_call': 1}, 'right': {}},
                  source_sha256='e' * 64)
    comparison = dict(scope_sha256='a' * 64, receipt_sha256='1' * 64,
                      plan_sha256='2' * 64, brief_sha256='3' * 64,
                      findings={'left': {}, 'right': {}}, source_sha256=None)
    proposed = dict(phase='proposed', origin=origin, scope='static_review_order',
                    worker_guidance=False, live_dispatch_authorized=False, state='review_required')
    shadow = dict(proposed, phase='shadow', comparison=comparison,
                  proposed_from=digest(proposed), eligible=True)
    pin = digest(shadow)
    active = dict(shadow, phase='active', approved_review_order_sha256=pin)
    rolled_back = dict(active, phase='rolled_back', restored_from=digest(active))

    assert review_order_transition(shadow, shadow, 'status') == shadow
    for bad_pin in (None, pin[:-1], '0' * 64):
        with pytest.raises(ValueError):
            review_order_transition(shadow, shadow, 'promote', bad_pin)
    assert review_order_transition(shadow, shadow, 'promote', pin) == active
    with pytest.raises(ValueError):
        review_order_transition(shadow, active, 'promote', pin)
    assert review_order_transition(shadow, active, 'rollback') == rolled_back
    assert review_order_transition(shadow, rolled_back, 'status') == rolled_back
    with pytest.raises(ValueError):
        review_order_transition(shadow, rolled_back, 'promote', pin)
    with pytest.raises(ValueError):
        review_order_transition(shadow, rolled_back, 'rollback')

    for changes in ({'eligible': False}, {'eligible': 1}, {'eligible': None},
                    {'worker_guidance': True}, {'live_dispatch_authorized': True},
                    {'scope': 'other'}, {'state': 'active'}):
        altered = dict(shadow, **changes)
        with pytest.raises(ValueError):
            review_order_transition(altered, altered, 'promote', digest(altered))
    tampered = dict(active, approved_review_order_sha256='0' * 64)
    with pytest.raises(ValueError):
        review_order_transition(shadow, tampered, 'rollback')


@pytest.mark.asyncio
async def test_named_intake_is_private_immutable_and_separate(owner_feedback_preview, tmp_path, caplog):
    preview = owner_feedback_preview
    root = tmp_path / "factory-intake"

    async def command(args, number):
        preview.send.reset_mock()
        preview.set_message("feedback " + args, number)
        preview.observe()
        await preview.dispatch("feedback " + args)
        return _protected_reply(preview.send)

    assert "No intake" in await command("Status(sample)", 8)
    assert not root.exists()
    goal = "Show a running total."
    reply = await command("New(sample) " + goal, 9)
    task, = root.iterdir()
    record, = task.iterdir()
    assert task.name == record.stem and stat.S_IMODE(task.stat().st_mode) == 0o700
    raw = record.read_bytes()
    data = json.loads(raw)
    assert data["task_id"] == "sample" and data["message_id"] == 9 and data["goal"] == goal
    assert data["state"] == "review_required" and data["live_dispatch_authorized"] is False
    assert record.stem == data["intake_sha256"] and hashlib.sha256(raw).hexdigest() in reply
    assert stat.S_IMODE(root.stat().st_mode) == 0o700 and stat.S_IMODE(record.stat().st_mode) == 0o600
    assert goal not in reply and "No build started" in reply
    assert await command("Status(sample)", 10) == reply
    assert await command("New(sample) " + goal, 11) == reply
    assert "Nothing replaced" in await command("New(sample) Other goal.", 12)
    assert record.read_bytes() == raw
    assert "saved" in await command("New(second) " + goal, 13)
    assert len(list(root.iterdir())) == 2 and not preview.path.parent.exists()
    record.write_bytes(raw + b" ")
    assert "unconfirmed" in await command("Status(sample)", 14)
    assert goal not in caplog.text


@pytest.mark.asyncio
async def test_named_status_shows_only_current_sealed_build(monkeypatch, tmp_path):
    import telegram

    monkeypatch.setattr(telegram, "LinkPreviewOptions", NS)
    plugin_dir = tmp_path / "plugins" / "factory-owner-preview"
    plugin_dir.mkdir(parents=True, mode=0o700)
    plugin_dir.chmod(0o700)
    monkeypatch.setattr(plugin, "__file__", str(plugin_dir / "__init__.py"))
    url = "https://example.invalid/synthetic-preview"
    receipt = "a" * 64
    binding = (b"sealed", {"shadow": {"comparison": {"receipt_sha256": receipt}}})
    summary = [(b"summary", "Two synthetic workers completed.")]
    monkeypatch.setattr(plugin, "_lesson_binding", lambda: binding)
    monkeypatch.setattr(plugin, "_invocation_summary", lambda _: summary[0])
    monkeypatch.setattr(plugin, "_validated_result", lambda *, released: (42, 56, url, "b" * 64))
    bindings, bot, event = _registered_preview("feedback")

    async def send_message(**kwargs):
        return NS(chat=NS(type="private", id=42), text=kwargs["text"], message_id=99,
                  has_protected_content=kwargs["protect_content"])

    bot.send_message = AsyncMock(side_effect=send_message)

    async def command(text, number):
        bot.send_message.reset_mock()
        event.text = event.raw_message.text = "/factory_preview feedback " + text
        event.message_id = event.source.message_id = str(number)
        event.raw_message.message_id = number
        bindings["observe"](event=event)
        await bindings["command"]("feedback " + text, source=event.source, platform="telegram")
        return _protected_reply(bot.send_message)

    goal = "Show a running total."
    await command("New(sample) " + goal, 8)
    result = await command("Status(sample)", 9)
    assert goal in result
    assert "Last completed build" in result
    assert url in result
    assert "Next blocker" in result
    assert receipt in result
    summary[0] = (b"different", "Changed synthetic summary.")
    drifted = await command("Status(sample)", 10)
    assert url not in drifted
    assert goal in drifted and "Next blocker" in drifted and "build unavailable" in drifted

    # Only a fresh registration of the installer-bound projection can expose it.
    module = plugin_dir / "__init__.py"
    module.write_bytes(b"# fixture\n")
    module.chmod(0o400)
    identity = hashlib.sha256(b"factory-intake-v1:42:56:sample").hexdigest()
    raw = (tmp_path / "factory-intake" / identity / (identity + ".json")).read_bytes()
    record = dict(receipt_sha256=hashlib.sha256(raw).hexdigest(), source_release="c" * 40,
                  plugin_sha256=hashlib.sha256(module.read_bytes()).hexdigest(),
                  preview_path="/tools/sample", artifact_sha256="d" * 64)
    seal = plugin_dir / "standalone-task.json"
    seal.write_bytes((json.dumps(record, sort_keys=True) + "\n").encode())
    seal.chmod(0o400)
    assert "Standalone preview" not in await command("Status(sample)", 11)
    bindings, bot, event = _registered_preview("feedback")
    bot.send_message = AsyncMock(side_effect=send_message)
    result = await command("Status(sample)", 12)
    assert "Standalone preview" in result and "https://example.invalid/tools/sample" in result
    assert "under review" in result and url not in result
    await command("New(other) Show a different total.", 13)
    assert "/tools/sample" not in await command("Status(other)", 14)
    seal.unlink()
    assert "/tools/sample" not in await command("Status(sample)", 15)
    record["preview_path"] = "//external.invalid/sample"
    seal.write_bytes((json.dumps(record, sort_keys=True) + "\n").encode())
    seal.chmod(0o400)
    assert plugin._task_release(standalone=True) is None


def test_named_release_status(monkeypatch, tmp_path):
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("requires POSIX file ownership checks")
    plugin_dir = tmp_path / "plugins" / "factory-owner-preview"
    plugin_dir.mkdir(parents=True, mode=0o700)
    plugin_dir.chmod(0o700)
    module = plugin_dir / "__init__.py"
    module.write_bytes(b"# synthetic plugin\n")
    module.chmod(0o400)
    monkeypatch.setattr(plugin, "__file__", str(module))
    plugin._intake_reply(42, 56, "New(sample) Show a total.", 1, 1.0)
    plugin._intake_reply(42, 56, "New(other) Show another total.", 2, 2.0)
    identity = hashlib.sha256(b"factory-intake-v1:42:56:sample").hexdigest()
    intake = tmp_path / "factory-intake" / identity / (identity + ".json")
    receipt = hashlib.sha256(intake.read_bytes()).hexdigest()
    release = "a" * 40
    record = dict(receipt_sha256=receipt, source_release=release,
                  plugin_sha256=hashlib.sha256(module.read_bytes()).hexdigest())
    seal = plugin_dir / "released-task.json"
    seal.write_bytes((json.dumps(record, sort_keys=True) + "\n").encode())
    seal.chmod(0o400)
    binding = plugin._task_release()
    assert binding == (receipt, release)
    status = plugin._intake_reply(42, 56, "Status(sample)", 3, 3.0,
                                  dashboard=True, task_release=binding)
    assert "Source release" in status and release[:12] in status
    assert "scope and worker plan need review" not in status
    other = plugin._intake_reply(42, 56, "Status(other)", 4, 4.0,
                                 dashboard=True, task_release=binding)
    assert "Source release" not in other
    assert "scope and worker plan need review" in other
    mismatch = plugin._intake_reply(42, 56, "Status(sample)", 5, 5.0,
                                    dashboard=True, task_release=("b" * 64, release))
    assert "Source release" not in mismatch
    assert "scope and worker plan need review" in mismatch

    module.chmod(0o600)
    module.write_bytes(b"# changed synthetic plugin\n")
    module.chmod(0o400)
    assert plugin._task_release() is None
    drifted = plugin._intake_reply(42, 56, "Status(sample)", 6, 6.0,
                                   dashboard=True, task_release=plugin._task_release())
    assert "Source release" not in drifted
    assert "scope and worker plan need review" in drifted


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", ["Compare totals/averages.", "Compare totals; show averages.", "A" * 229])
async def test_named_intake_guidance_for_rejected_brief(owner_feedback_preview, tmp_path, goal):
    preview = owner_feedback_preview
    action = "feedback New(sample) " + goal
    preview.set_message(action, 11)
    preview.observe()
    preview.send.assert_not_awaited()
    await preview.dispatch(action)
    preview.send.assert_awaited_once()
    text = preview.send.await_args.kwargs["text"]
    assert text.startswith("Request not saved.") and "240" in text and goal not in text
    await preview.dispatch(action)
    preview.send.assert_awaited_once()
    assert not (tmp_path / "factory-intake").exists() and not preview.path.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["nonowner", "entity", "changed"])
async def test_named_intake_guidance_requires_owner_witness(owner_feedback_preview, reason):
    preview = owner_feedback_preview
    action = "feedback New(sample) Compare totals/averages."
    preview.set_message(action, 12)
    event = preview.event
    if reason == "nonowner":
        event.raw_message.from_user.id = event.raw_message.chat.id = 43
    elif reason == "entity":
        event.raw_message.entities = []
    preview.observe()
    await preview.dispatch(action + " changed" if reason == "changed" else action)
    preview.send.assert_not_awaited()
