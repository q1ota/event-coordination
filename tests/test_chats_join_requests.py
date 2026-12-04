from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from event_coordination.bot.model import Reply
from event_coordination.bot.telegram import TelegramClient, TelegramError, deliver_update, poll, private_update
from event_coordination.chats.join_requests import JoinRequestHandler, parse_join_request
from event_coordination.chats.store import ChatStore
from event_coordination.chats.telegram import GroupBot
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatAccessService, U1EventMembership
from event_coordination.identity.gateway import IdentityGateway
from event_coordination.identity.policy import AgePolicy
from event_coordination.identity.registration import RegistrationService
from event_coordination.identity.repository import IdentityRepository
from event_coordination.storage import Store
from tests.test_chats_telegram import RecordingClient


def join_update(update_id=7, chat_id=-1001, user_id=1001):
    return {
        "update_id": update_id,
        "chat_join_request": {
            "chat": {"id": chat_id, "type": "supergroup", "title": "Координация"},
            "from": {"id": user_id, "is_bot": False, "first_name": "User"},
            "user_chat_id": user_id,
            "date": 1,
        },
    }


class CaptureAssistant:
    def __init__(self):
        self.seen = []

    def handle(self, incoming):
        self.seen.append(incoming)
        return Reply("ok")


class JoinRequestHandlerTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = IdentityRepository(self.root / "identity.sqlite", age_policy=AgePolicy())
        policy = AdmissionPolicy(16, "v1", "v1", "v1")
        registration = RegistrationService(self.repo)
        registration.add_territory("kazan", "Tatarstan", "Kazan")
        registration.add_direction("education", "Education")
        self.gateway = IdentityGateway(self.repo, policy=policy, review_enabled=True)
        self.pending(1001)
        BootstrapService(self.repo, policy=policy).initialize(1001, operator_ref="TEST", reason="Test")
        member = self.pending(1002)
        self.gateway.approve_registration(1001, target_id=member, reason="Test")
        domain = Store(self.root / "events.sqlite")
        self.access = ChatAccessService(self.repo, event_member=U1EventMembership(domain))
        self.store = ChatStore(self.root / "chats.sqlite")
        self.store.bind(
            kind="coordination", scope_id="", telegram_chat_id=-1001,
            title="Координация", bot_id=10,
        )
        self.client = RecordingClient({
            "getChatMember": {
                "status": "administrator", "user": {"id": 10},
                "can_invite_users": True, "can_restrict_members": True,
            },
            "approveChatJoinRequest": True,
            "declineChatJoinRequest": True,
        })
        self.handler = JoinRequestHandler(self.store, self.access, GroupBot(self.client))

    def pending(self, sender):
        user = self.gateway.start_registration(sender)
        self.gateway.update_my_profile(
            sender, display_name="Synthetic user", territory_id="kazan",
            birth_date=date(2000, 1, 1), interests=("education",), help_types=("organization",),
        )
        for kind in ("rules", "personal_data"):
            self.gateway.accept_my_consent(sender, consent_type=kind, version="v1")
        self.gateway.submit_my_registration(sender)
        return user.user_id

    def test_allowed_request_is_approved(self):
        record = self.handler.handle(join_update())
        self.assertEqual(record["decision"], "approve")
        self.assertEqual(record["allowed"], 1)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(
            [name for name, *_ in self.client.calls],
            ["getChatMember", "approveChatJoinRequest"],
        )
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])

    def test_denied_request_is_declined(self):
        record = self.handler.handle(join_update(user_id=1002))
        self.assertEqual(record["decision"], "decline")
        self.assertEqual(record["allowed"], 0)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(self.client.calls[-1][0], "declineChatJoinRequest")

    def test_unknown_chat_is_declined(self):
        record = self.handler.handle(join_update(chat_id=-1099))
        self.assertEqual(record["decision"], "decline")
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(
            [name for name, *_ in self.client.calls],
            ["declineChatJoinRequest"],
        )

    def test_same_update_is_not_approved_twice(self):
        first = self.handler.handle(join_update())
        second = self.handler.handle(join_update())
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(sum(name == "approveChatJoinRequest" for name, *_ in self.client.calls), 1)
        self.assertEqual(self.store.get_join_request(7)["status"], "succeeded")

    def test_telegram_error_is_not_success_and_can_retry(self):
        self.client.results["approveChatJoinRequest"] = TelegramError(403)
        failed = self.handler.handle(join_update())
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.store.get_join_request(7)["status"], "failed")
        self.client.results["approveChatJoinRequest"] = True
        retried = self.handler.handle(join_update())
        self.assertEqual(retried["status"], "succeeded")
        self.assertEqual(sum(name == "approveChatJoinRequest" for name, *_ in self.client.calls), 2)

    def test_missing_bot_invite_right_is_not_success(self):
        self.client.results["getChatMember"] = {
            "status": "administrator", "user": {"id": 10},
            "can_invite_users": False, "can_restrict_members": True,
        }
        record = self.handler.handle(join_update())
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error"], "bot cannot manage join requests")
        self.assertNotIn("approveChatJoinRequest", [name for name, *_ in self.client.calls])

    def test_ignores_private_updates(self):
        self.assertIsNone(self.handler.handle({
            "update_id": 3,
            "message": {"message_id": 1, "from": {"id": 1001, "is_bot": False},
                        "chat": {"id": 1001, "type": "private"}, "text": "/start"},
        }))
        self.assertEqual(self.client.calls, [])


class JoinRequestRoutingTest(TestCase):
    def test_private_message_and_callback_still_reach_assistant(self):
        handler = type("Handler", (), {"handle": staticmethod(lambda update: None)})()
        assistant = CaptureAssistant()
        recorder = RecordingClient({"sendMessage": True, "answerCallbackQuery": True, "editMessageText": True})
        client = TelegramClient("123:synthetic")
        client.call = recorder.call
        message = {
            "update_id": 11,
            "message": {"message_id": 4, "from": {"id": 42, "is_bot": False},
                        "chat": {"id": 42, "type": "private"}, "text": "/start"},
        }
        deliver_update(client, assistant, 10, message, join_handler=handler)
        self.assertEqual(assistant.seen[0].sender, 42)
        self.assertEqual(assistant.seen[0].text, "/start")
        incoming, query_id = private_update({
            "update_id": 12,
            "callback_query": {
                "id": "q", "from": {"id": 42, "is_bot": False}, "data": "token",
                "message": {"message_id": 9, "from": {"id": 10, "is_bot": True},
                            "chat": {"id": 42, "type": "private"}},
            },
        }, 10)
        self.assertEqual((incoming.sender, incoming.callback, query_id), (42, "token", "q"))
        deliver_update(client, assistant, 10, {
            "update_id": 12,
            "callback_query": {
                "id": "q", "from": {"id": 42, "is_bot": False}, "data": "token",
                "message": {"message_id": 9, "from": {"id": 10, "is_bot": True},
                            "chat": {"id": 42, "type": "private"}},
            },
        }, join_handler=handler)
        self.assertEqual(assistant.seen[1].callback, "token")
        self.assertEqual(recorder.calls[1][0], "answerCallbackQuery")

    def test_join_request_does_not_enter_private_dialog(self):
        seen = []

        class Handler:
            def handle(self, update):
                seen.append(update)
                return {"status": "succeeded"}

        assistant = CaptureAssistant()
        client = RecordingClient()
        deliver_update(client, assistant, 10, join_update(), join_handler=Handler())
        self.assertEqual(len(seen), 1)
        self.assertEqual(assistant.seen, [])
        self.assertEqual(client.calls, [])

    def test_poll_still_has_a_single_get_updates(self):
        from inspect import getsource, signature

        self.assertEqual(getsource(poll).count("getUpdates"), 1)
        self.assertIn("join_handler", signature(poll).parameters)
        self.assertIn("join_handler", signature(deliver_update).parameters)

    def test_parse_rejects_private_chat_ids(self):
        self.assertIsNone(parse_join_request(join_update(chat_id=42)))
        self.assertIsNone(parse_join_request({"update_id": 1, "message": {}}))
