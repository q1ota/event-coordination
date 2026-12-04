from datetime import date
from inspect import getsource, signature
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from event_coordination.bot.model import Reply
from event_coordination.bot.telegram import TelegramClient, TelegramError, deliver_update, poll, private_update
from event_coordination.chats.join_requests import JoinRequestHandler
from event_coordination.chats.revocation import MembershipRevocation
from event_coordination.chats.store import ChatStore
from event_coordination.chats.telegram import GroupBot
from event_coordination.errors import Conflict, NotFound
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatAccessService, ChatKind, U1EventMembership
from event_coordination.identity.gateway import IdentityGateway
from event_coordination.identity.models import Role
from event_coordination.identity.policy import AgePolicy
from event_coordination.identity.registration import RegistrationService
from event_coordination.identity.repository import IdentityRepository
from event_coordination.storage import Store
from tests.test_chats_join_requests import CaptureAssistant, join_update
from tests.test_chats_telegram import RecordingClient


class MembershipRevocationTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = IdentityRepository(self.root / "identity.sqlite", age_policy=AgePolicy())
        policy = AdmissionPolicy(16, "v1", "v1", "v1")
        self.profiles = RegistrationService(self.repo)
        self.profiles.add_territory("kazan", "Tatarstan", "Kazan")
        self.profiles.add_direction("education", "Education")
        self.gateway = IdentityGateway(
            self.repo, policy=policy, review_enabled=True,
            grantable_roles=frozenset({Role.TERRITORY_COORDINATOR}),
        )
        self.pending(1001)
        BootstrapService(self.repo, policy=policy).initialize(1001, operator_ref="TEST", reason="Test")
        self.member = self.pending(1002)
        self.gateway.approve_registration(1001, target_id=self.member, reason="Test")
        self.gateway.grant_role(
            1001, target_id=self.member, role=Role.TERRITORY_COORDINATOR,
            scope_id="kazan", reason="Test",
        )
        domain = Store(self.root / "events.sqlite")
        self.access = ChatAccessService(self.repo, event_member=U1EventMembership(domain))
        self.store = ChatStore(self.root / "chats.sqlite")
        self.store.bind(
            kind="territory", scope_id="kazan", telegram_chat_id=-1002,
            title="Казань", bot_id=10,
        )
        self.client = RecordingClient({
            "getChatMember": {
                "status": "administrator", "user": {"id": 10},
                "can_invite_users": True, "can_restrict_members": True,
            },
            "banChatMember": True,
            "unbanChatMember": True,
            "approveChatJoinRequest": True,
            "declineChatJoinRequest": True,
        })
        self.bot = GroupBot(self.client)
        self.revocation = MembershipRevocation(self.store, self.access, self.bot, self.profiles)
        self.joins = JoinRequestHandler(self.store, self.access, self.bot)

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

    def drop_access(self):
        self.gateway.revoke_role(
            1001, target_id=self.member, role=Role.TERRITORY_COORDINATOR,
            scope_id="kazan", reason="Revoke chat",
        )

    def restore_access(self):
        self.gateway.grant_role(
            1001, target_id=self.member, role=Role.TERRITORY_COORDINATOR,
            scope_id="kazan", reason="Restore chat",
        )

    def test_successful_revoke_bans_then_unbans(self):
        self.drop_access()
        record = self.revocation.revoke(
            kind=ChatKind.TERRITORY, scope_id="kazan", user_id=self.member, reason="Role revoked",
        )
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["telegram_chat_id"], -1002)
        self.assertEqual(record["telegram_user_id"], 1002)
        self.assertEqual(record["reason"], "Role revoked")
        self.assertIsNone(record["error"])
        self.assertTrue(record["processed_at"])
        self.assertEqual(
            [name for name, *_ in self.client.calls],
            ["getChatMember", "banChatMember", "unbanChatMember"],
        )
        self.assertEqual(
            self.client.calls[1][1],
            {"chat_id": -1002, "user_id": 1002},
        )
        self.assertEqual(
            self.client.calls[2][1],
            {"chat_id": -1002, "user_id": 1002, "only_if_banned": True},
        )
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])

    def test_repeat_revoke_is_safe(self):
        self.drop_access()
        first = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="once",
        )
        second = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="again",
        )
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(second["reason"], "again")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 2)
        self.assertEqual(sum(name == "unbanChatMember" for name, *_ in self.client.calls), 2)
        self.assertEqual(self.store.latest_revocation(-1002, 1002)["id"], second["id"])

    def test_unknown_chat(self):
        self.drop_access()
        with self.assertRaises(NotFound):
            self.revocation.revoke(kind="territory", scope_id="other", telegram_user_id=1002, reason="x")
        self.assertEqual(self.client.calls, [])
        self.assertIsNone(self.store.latest_revocation(-1002, 1002))

    def test_unknown_user(self):
        self.drop_access()
        with self.assertRaises(NotFound):
            self.revocation.revoke(kind="territory", scope_id="kazan", user_id="missing", reason="x")
        with self.assertRaises(NotFound):
            self.revocation.revoke(kind="territory", scope_id="kazan", telegram_user_id=0, reason="x")
        with self.assertRaises(NotFound):
            self.revocation.revoke(kind="territory", scope_id="kazan", reason="x")
        self.assertEqual(self.client.calls, [])

    def test_still_has_access_is_not_kicked(self):
        with self.assertRaises(Conflict):
            self.revocation.revoke(kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x")
        self.assertEqual(self.client.calls, [])
        self.assertIsNone(self.store.latest_revocation(-1002, 1002))

    def test_user_not_participant_is_treated_as_already_absent(self):
        self.drop_access()
        self.client.results["banChatMember"] = TelegramError(
            400, description="Bad Request: USER_NOT_PARTICIPANT",
        )
        record = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 1)
        self.assertEqual(sum(name == "unbanChatMember" for name, *_ in self.client.calls), 1)

    def test_unknown_http_400_is_not_success(self):
        self.drop_access()
        self.client.results["banChatMember"] = TelegramError(
            400, description="Bad Request: unexpected",
        )
        failed = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "400")
        self.assertNotIn("unbanChatMember", [name for name, *_ in self.client.calls])
        self.assertEqual(self.store.latest_revocation(-1002, 1002)["status"], "failed")
        self.client.results["banChatMember"] = True
        retried = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(retried["status"], "succeeded")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 2)

    def test_admin_ban_error_is_not_success(self):
        self.drop_access()
        self.client.results["banChatMember"] = TelegramError(
            400, description="Bad Request: USER_ADMIN_INVALID",
        )
        failed = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(failed["status"], "failed")
        self.assertNotIn("unbanChatMember", [name for name, *_ in self.client.calls])
        self.assertEqual(self.store.latest_revocation(-1002, 1002)["status"], "failed")

    def test_chat_admin_required_is_not_success(self):
        self.drop_access()
        self.client.results["banChatMember"] = TelegramError(
            400, description="Bad Request: CHAT_ADMIN_REQUIRED",
        )
        failed = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.store.latest_revocation(-1002, 1002)["status"], "failed")

    def test_ban_error_is_not_success_and_can_retry(self):
        self.drop_access()
        self.client.results["banChatMember"] = TelegramError(403)
        failed = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "403")
        self.assertNotIn("unbanChatMember", [name for name, *_ in self.client.calls])
        self.client.results["banChatMember"] = True
        retried = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(retried["status"], "succeeded")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 2)

    def test_telegram_api_error_leaves_retry(self):
        self.drop_access()
        self.client.results["banChatMember"] = TelegramError(500)
        with self.assertRaises(TelegramError):
            self.revocation.revoke(
                kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
            )
        failed = self.store.latest_revocation(-1002, 1002)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "500")
        self.client.results["banChatMember"] = True
        retried = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(retried["status"], "succeeded")

    def test_unban_error_is_not_success(self):
        self.drop_access()
        self.client.results["unbanChatMember"] = TelegramError(403)
        failed = self.revocation.revoke(
            kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x",
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "403")

    def test_join_request_after_revoke_is_declined(self):
        self.assertEqual(self.joins.handle(join_update(1, -1002, 1002))["decision"], "approve")
        self.drop_access()
        self.revocation.revoke(kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x")
        declined = self.joins.handle(join_update(2, -1002, 1002))
        self.assertEqual(declined["decision"], "decline")
        self.assertEqual(declined["allowed"], 0)
        self.assertEqual(declined["status"], "succeeded")
        self.assertEqual(self.store.get_join_request(1)["decision"], "approve")
        self.assertNotEqual(self.store.get_join_request(2)["decision"], "approve")

    def test_join_request_after_u2_restore_is_approved(self):
        self.drop_access()
        self.revocation.revoke(kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x")
        self.assertEqual(self.joins.handle(join_update(3, -1002, 1002))["decision"], "decline")
        self.restore_access()
        with self.assertRaises(Conflict):
            self.revocation.revoke(kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x")
        approved = self.joins.handle(join_update(4, -1002, 1002))
        self.assertEqual(approved["decision"], "approve")
        self.assertEqual(approved["status"], "succeeded")

    def test_private_updates_still_work_with_revocation_present(self):
        self.drop_access()
        self.revocation.revoke(kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x")
        assistant = CaptureAssistant()
        recorder = RecordingClient({"sendMessage": True, "answerCallbackQuery": True, "editMessageText": True})
        client = TelegramClient("123:synthetic")
        client.call = recorder.call
        deliver_update(client, assistant, 10, {
            "update_id": 11,
            "message": {"message_id": 4, "from": {"id": 42, "is_bot": False},
                        "chat": {"id": 42, "type": "private"}, "text": "/start"},
        }, join_handler=self.joins)
        self.assertEqual(assistant.seen[0].text, "/start")
        incoming, query_id = private_update({
            "update_id": 12,
            "callback_query": {
                "id": "q", "from": {"id": 42, "is_bot": False}, "data": "token",
                "message": {"message_id": 9, "from": {"id": 10, "is_bot": True},
                            "chat": {"id": 42, "type": "private"}},
            },
        }, 10)
        self.assertEqual((incoming.callback, query_id), ("token", "q"))
        deliver_update(client, assistant, 10, {
            "update_id": 12,
            "callback_query": {
                "id": "q", "from": {"id": 42, "is_bot": False}, "data": "token",
                "message": {"message_id": 9, "from": {"id": 10, "is_bot": True},
                            "chat": {"id": 42, "type": "private"}},
            },
        }, join_handler=self.joins)
        self.assertEqual(assistant.seen[1].callback, "token")
        self.assertEqual(recorder.calls[1][0], "answerCallbackQuery")
        self.assertEqual(Reply("ok").text, "ok")
        self.assertEqual(getsource(poll).count("getUpdates"), 1)
        self.assertIn("join_handler", signature(poll).parameters)
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])
