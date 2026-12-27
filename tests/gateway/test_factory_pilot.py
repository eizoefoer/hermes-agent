from types import SimpleNamespace as NS
from unittest import TestCase

from gateway.factory_pilot import admits_private_build


def command(uid=42):
    return NS(
        text="/factory_preview", message_type=NS(value="command"),
        source=NS(platform=NS(value="telegram"), chat_type="dm", user_id=str(uid), chat_id=str(uid)),
        raw_message=NS(text="/factory_preview", from_user=NS(is_bot=False, id=uid),
                       chat=NS(type="private", id=uid)),
    )


class PrivateBuildTests(TestCase):
    def test_result_requires_exact_command_and_existing_controls(self):
        event = command()
        event.text = event.raw_message.text = "/factory_preview result"
        self.assertTrue(admits_private_build(event, owner_id=42, authorized=True, result=True))
        self.assertFalse(admits_private_build(event, owner_id=42, authorized=True))
        self.assertFalse(admits_private_build(command(), owner_id=42, authorized=True, result=True))

        for path, value in [
            ("internal", True), ("source.platform.value", "discord"),
            ("source.chat_type", "group"), ("source.chat_id", "7"),
            ("source.user_id", "7"), ("raw_message.chat.id", 7),
            ("raw_message.chat.type", "supergroup"), ("raw_message.from_user", None),
            ("raw_message.from_user.is_bot", True), ("raw_message.from_user.id", 7),
            ("raw_message.forward_origin", True), ("raw_message.via_bot", True),
            ("raw_message.edit_date", True), ("raw_message.reply_to_message", True),
            ("raw_message.sender_chat", True), ("raw_message", None),
            ("raw_message.text", "/factory_preview"), ("text", "/factory_preview result extra"),
        ]:
            with self.subTest(path=path):
                event = obj = command()
                event.text = event.raw_message.text = "/factory_preview result"
                *parts, key = path.split(".")
                for part in parts:
                    obj = getattr(obj, part)
                setattr(obj, key, value)
                self.assertFalse(admits_private_build(event, owner_id=42, authorized=True, result=True))

        event = command()
        event.text = event.raw_message.text = "/factory_preview result"
        for owner, authorized in [(7, True), (None, True), (42, False)]:
            self.assertFalse(admits_private_build(event, owner_id=owner, authorized=authorized, result=True))

    def test_requires_both_authorities(self):
        self.assertTrue(admits_private_build(command(), owner_id=42, authorized=True))
        for uid, owner, allowed in [(7, 42, True), (42, None, True), (42, 42, False)]:
            self.assertFalse(admits_private_build(command(uid), owner_id=owner, authorized=allowed))

    def test_rejects_indirect_or_changed_input(self):
        for path, value in [
            ("internal", True), ("source.platform.value", "discord"),
            ("source.chat_type", "group"), ("source.chat_id", "7"),
            ("source.user_id", "7"), ("raw_message.chat.id", 7),
            ("raw_message.chat.type", "supergroup"), ("raw_message.from_user", None),
            ("raw_message.from_user.is_bot", True), ("raw_message.from_user.id", 7),
            ("raw_message.forward_origin", True), ("raw_message.via_bot", True),
            ("raw_message.edit_date", True), ("raw_message.reply_to_message", True),
            ("raw_message.sender_chat", True), ("raw_message", None),
            ("raw_message.text", "/factory_preview extra"), ("text", "/factory_preview extra"),
        ]:
            with self.subTest(path=path):
                event = obj = command()
                *parts, key = path.split(".")
                for part in parts:
                    obj = getattr(obj, part)
                setattr(obj, key, value)
                self.assertFalse(admits_private_build(event, owner_id=42, authorized=True))


class GatewayPilotTests(TestCase):
    def test_busy_preview_never_reaches_queue_or_steering(self):
        import asyncio
        from unittest.mock import Mock
        from gateway.config import Platform
        from tests.gateway.test_unknown_command import _make_runner

        runner = _make_runner()
        runner._is_user_authorized = lambda source: True
        runner._private_factory_pilot = NS(owner_id=42)
        runner.adapters = {Platform.TELEGRAM: object()}
        runner._queue_during_drain_enabled = lambda: True
        runner._queue_or_replace_pending_event = Mock()
        event = command()
        event.source.platform = Platform.TELEGRAM
        event.get_command = lambda: "factory_preview"
        runner._is_user_authorized = Mock(side_effect=RuntimeError("auth unavailable"))
        for draining in (False, True):
            runner._draining = draining
            self.assertTrue(asyncio.run(runner._handle_active_session_busy_message(event, "busy")))
        runner._is_user_authorized.assert_not_called()
        runner._is_user_authorized = lambda source: True
        runner._queue_or_replace_pending_event.assert_not_called()
        runner._private_factory_pilot = None
        runner.adapters = {}
        runner._draining = False
        self.assertFalse(asyncio.run(runner._handle_active_session_busy_message(event, "busy")))

    def test_owner_only_fixed_brief(self):
        import asyncio
        from unittest.mock import AsyncMock
        from gateway.run import GatewayRunner
        from gateway.platforms.base import MessageEvent, MessageType
        from gateway.config import Platform

        from tests.gateway.test_unknown_command import _make_runner
        runner = _make_runner()
        runner.session_store = None
        runner._is_user_authorized = lambda source: True
        submit = AsyncMock(return_value="queued for review")
        runner._private_factory_pilot = NS(owner_id=42, submit_approved_brief=submit)

        def invoke(uid=42, text="/factory_preview", internal=False):
            src = command(uid)
            from gateway.session import SessionSource
            src.source = SessionSource(platform=Platform.TELEGRAM, chat_type="dm", user_id=str(uid), chat_id=str(uid))
            src.source.user_name = "synthetic"
            src.raw_message.text = text
            event = MessageEvent(text=text, source=src.source, message_type=MessageType.COMMAND,
                                 raw_message=src.raw_message, internal=internal)
            return asyncio.run(runner._handle_message(event))

        self.assertIsNone(invoke(7))
        self.assertIsNone(invoke(internal=True))
        self.assertIsNone(invoke(text="/factory_preview extra"))
        runner._draining = True
        self.assertIsNone(invoke())
        runner._draining = False
        runner._check_slash_access = lambda *args: "denied"
        self.assertEqual(invoke(), "denied")
        runner._check_slash_access = lambda *args: None
        runner.hooks.emit_collect.return_value = [{"decision": "rewrite", "command_name": "help"}]
        self.assertIsNone(invoke())
        for malformed in ("invalid", {}, {"decision": " "}, {"decision": "unrecognized"}):
            runner.hooks.emit_collect.return_value = [malformed]
            self.assertIsNone(invoke())
        runner.hooks.emit_collect.return_value = []
        from gateway.hooks import HookRegistry
        runner.hooks = HookRegistry()
        def broken_hook(*args):
            raise ValueError("fixture hook failure")
        runner.hooks._handlers["command:*"] = [broken_hook]
        self.assertIsNone(invoke())
        self.assertEqual(asyncio.run(runner.hooks.emit_collect("command:help")), [])
        def pending_update(*args):
            class Pending(dict):
                def get(self, key, default=None):
                    return True
            runner._update_prompt_pending = Pending()
        runner.hooks._handlers["command:*"] = [pending_update]
        self.assertIsNone(invoke())
        runner._update_prompt_pending = {}
        runner.hooks._handlers.clear()
        submit.assert_not_awaited()
        self.assertEqual(invoke(), "queued for review")
        submit.assert_awaited_once()
        import json
        brief = json.loads(submit.await_args.args[0])
        self.assertEqual(brief["task_id"], "practice-points")
        self.assertEqual([a["paths"] for a in brief["arms"]], [["awards.py"], ["total.py"]])
        runner._is_user_authorized = lambda source: False
        runner._get_unauthorized_dm_behavior = lambda platform: "ignore"
        self.assertIsNone(invoke())
        submit.assert_awaited_once()


def test_disabled_preview_uses_normal_unknown_command_path():
    import asyncio
    from unittest.mock import AsyncMock
    from tests.gateway.test_unknown_command import _make_event, _make_runner

    runner = _make_runner()
    runner._run_agent = AsyncMock(side_effect=AssertionError("unexpected inference"))
    result = asyncio.run(runner._handle_message(_make_event("/factory_preview")))
    assert "Unknown command" in result and "/factory_preview" in result
    runner._run_agent.assert_not_called()


class ChannelTests(TestCase):
    def test_rejects_unpinned_result_before_socket_io(self):
        from unittest.mock import Mock
        from gateway.factory_pilot import ReviewChannel

        url = "https://example.invalid/private"
        for result in [
            (b"deliberately unapproved brief", url),
            (b"deliberately unapproved brief", "http://example.invalid/private"),
            (b"deliberately unapproved brief", ""),
            ("not bytes", url), (b"unapproved", None),
            (b"unapproved",), (b"unapproved", url, "extra"),
            [b"unapproved", url], "invalid",
        ]:
            with self.subTest(result=result):
                channel = Mock()
                with self.assertRaises(ValueError):
                    ReviewChannel(42, channel, result=result)
                channel.getpeername.assert_not_called()
                channel.setblocking.assert_not_called()
                channel.send.assert_not_called()
                channel.sendall.assert_not_called()

    def test_fail_closed(self):
        import asyncio
        import socket
        from gateway.factory_pilot import ReviewChannel, practice_brief, PracticeAlreadyReserved

        import hashlib
        pin = hashlib.sha256(practice_brief()).hexdigest().encode()
        old = b"review_required " + pin
        result = b"a754d3a49a7f72e3b369b7803549892132878f49a6a04cba8e48453eba3720e1"
        acceptance = b"3fded5fc5b99e599dd3983b7df648e82fa999480ab16e1f2e74100b10c352f2e"
        wrong = b"0" * 64
        for answer in (old + b"\n", old + b" " + wrong + b" " + acceptance + b"\n",
                       old + b" " + result + b" " + wrong + b"\n", b'', b'review_required wrong\n', b'x'*258, b'https://invalid.example'):
            client, peer = socket.socketpair()
            with peer, client:
                pilot = ReviewChannel(42, client)
                peer.sendall(answer)
                peer.shutdown(socket.SHUT_WR)
                reply = asyncio.run(pilot.submit_approved_brief(practice_brief()))
                self.assertIn("Could not confirm", reply)
                self.assertEqual(peer.recv(4096), practice_brief())
                with self.assertRaises(PracticeAlreadyReserved):
                    asyncio.run(pilot.submit_approved_brief(practice_brief()))


def test_normal_startup_does_not_provision_review():
    from gateway.run import GatewayRunner
    from gateway.config import GatewayConfig
    import pytest

    assert getattr(GatewayRunner(GatewayConfig()), "_private_factory_pilot", None) is None
    with pytest.raises(TypeError):
        GatewayRunner(GatewayConfig(), review_channel=object())
