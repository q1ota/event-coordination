from datetime import date
from inspect import getsource, signature
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from event_coordination.bot.model import Reply
from event_coordination.bot.telegram import TelegramClient, TelegramError, deliver_update, poll, private_update
from event_coordination.chats.__main__ import main
from event_coordination.chats.join_requests import JoinRequestHandler
from event_coordination.chats.reconcile import MembershipReconciler
from event_coordination.chats.revocation import MembershipRevocation
from event_coordination.chats.store import ChatStore
from event_coordination.chats.telegram import GroupBot
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatAccessService, ChatKind, U1EventMembership
from event_coordination.identity.gateway import IdentityGateway
from event_coordination.identity.models import Role
from event_coordination.identity.policy import AgePolicy
from event_coordination.identity.registration import RegistrationService
from event_coordination.identity.repository import IdentityRepository
from event_coordination.storage import Store
from tests.test_chats_bind import admin_client
from tests.test_chats_join_requests import CaptureAssistant
from tests.test_chats_telegram import RecordingClient


class BoomOnSecond:
    def __init__(self, inner):
        self.inner = inner
        self.calls = 0

    def can_access_sender(self, *args, **kwargs):
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("U2 unavailable")
        return self.inner.can_access_sender(*args, **kwargs)


class MembershipReconcilerTest(TestCase):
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
        self.other = self.pending(1003)
        self.gateway.approve_registration(1001, target_id=self.member, reason="Test")
        self.gateway.approve_registration(1001, target_id=self.other, reason="Test")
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
            "getChatAdministrators": [
                {"status": "administrator", "user": {"id": 10, "is_bot": True}},
            ],
            "banChatMember": True,
            "unbanChatMember": True,
        })
        self.bot = GroupBot(self.client)
        self.revocation = MembershipRevocation(self.store, self.access, self.bot, self.profiles)
        self.reconciler = MembershipReconciler(self.store, self.access, self.revocation, interval=3600)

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

    def remember(self, chat_id, user_id, update_id):
        self.store.begin_join_request(
            update_id=update_id, telegram_chat_id=chat_id, telegram_user_id=user_id,
            allowed=True, decision="approve",
        )
        self.store.finish_join_request(update_id, status="succeeded")

    def drop_member(self):
        self.gateway.revoke_role(
            1001, target_id=self.member, role=Role.TERRITORY_COORDINATOR,
            scope_id="kazan", reason="Revoke chat",
        )

    def test_known_member_with_access_is_kept(self):
        self.remember(-1002, 1002, 1)
        rows = self.reconciler.reconcile()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "keep")
        self.assertEqual(rows[0]["allowed"], 1)
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertNotIn("banChatMember", [name for name, *_ in self.client.calls])
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])

    def mark_archived(self, event_id, chat_id, status="archived"):
        row = self.store.ensure_chat_archive(event_id=event_id, telegram_chat_id=chat_id)
        if status == "pending":
            return row
        return self.store.finish_chat_archive(row["id"], status=status, attempted=True)

    def user_ids_for(self, method):
        return [
            params.get("user_id")
            for name, params, *_ in self.client.calls
            if name == method
        ]

    def bind_coordination(self):
        self.store.bind(
            kind=ChatKind.COORDINATION, scope_id="", telegram_chat_id=-1001,
            title="Координация", bot_id=10,
        )
        self.client.results["getChatAdministrators"] = [
            {"status": "administrator", "user": {"id": 10, "is_bot": True}},
            {"status": "administrator", "user": {"id": 1002, "is_bot": False}},
        ]

    def assert_blocking_archive_keeps_members(self, status):
        event_id = str(uuid4())
        coordination_id = str(uuid4())
        self.store.bind(
            kind=ChatKind.EVENT, scope_id=event_id, telegram_chat_id=-2002,
            title="Рабочий чат", bot_id=10,
        )
        self.bind_coordination()
        self.remember(-2002, 1002, 21)
        self.remember(-2002, 10, 22)
        self.remember(-1001, 1002, 23)
        self.remember(-1001, 10, 24)
        self.mark_archived(event_id, -2002, status=status)
        self.mark_archived(coordination_id, -1001, status=status)
        self.drop_member()
        rows = self.reconciler.reconcile()
        event_rows = [row for row in rows if row["telegram_chat_id"] == -2002]
        coordination_rows = [row for row in rows if row["telegram_chat_id"] == -1001]
        self.assertEqual([row["telegram_user_id"] for row in event_rows], [1002])
        self.assertTrue(all(row["action"] == "keep" for row in event_rows))
        self.assertEqual([row["telegram_user_id"] for row in coordination_rows], [1002])
        self.assertTrue(all(row["action"] == "keep" for row in coordination_rows))
        self.assertEqual(self.user_ids_for("banChatMember"), [])
        self.assertEqual(self.user_ids_for("unbanChatMember"), [])
        self.assertEqual(self.store.list_known_members(-2002), [10, 1002])
        self.assertEqual(self.store.list_known_members(-1001), [10, 1002])
        self.assertEqual(self.store.get_chat_archive(event_id)["status"], status)
        self.assertEqual(self.store.get_chat_archive(coordination_id)["status"], status)

    def test_known_member_without_access_is_revoked(self):
        self.remember(-1002, 1002, 1)
        self.drop_member()
        rows = self.reconciler.reconcile()
        self.assertEqual(rows[0]["action"], "revoke")
        self.assertEqual(rows[0]["allowed"], 0)
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 1)
        self.assertEqual(sum(name == "unbanChatMember" for name, *_ in self.client.calls), 1)

    def test_repeat_reconcile_does_not_duplicate_revoke(self):
        self.remember(-1002, 1002, 1)
        self.drop_member()
        first = self.reconciler.reconcile()
        second = self.reconciler.reconcile()
        self.assertEqual(first[0]["status"], "succeeded")
        self.assertEqual(second[0]["action"], "revoke")
        self.assertEqual(second[0]["status"], "succeeded")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 1)

    def test_u2_error_does_not_mass_revoke(self):
        self.remember(-1002, 1002, 1)
        self.remember(-1002, 1003, 2)
        self.drop_member()
        failing = MembershipReconciler(
            self.store, BoomOnSecond(self.access), self.revocation, interval=0,
        )
        rows = failing.reconcile()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "skip")
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["error"], "access check failed")
        self.assertNotIn("banChatMember", [name for name, *_ in self.client.calls])

    def test_telegram_error_leaves_retry(self):
        self.remember(-1002, 1002, 1)
        self.drop_member()
        self.client.results["banChatMember"] = TelegramError(403)
        failed = self.reconciler.reconcile()
        self.assertEqual(failed[0]["status"], "failed")
        self.assertEqual(failed[0]["error"], "403")
        self.client.results["banChatMember"] = True
        retried = self.reconciler.reconcile()
        self.assertEqual(retried[0]["status"], "succeeded")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 2)

    def test_unknown_members_are_not_kicked(self):
        self.remember(-1002, 1002, 1)
        self.client.results["getChatAdministrators"] = [
            {"status": "creator", "user": {"id": 9999, "is_bot": False}},
            {"status": "administrator", "user": {"id": 10, "is_bot": True}},
        ]
        self.reconciler.reconcile()
        banned = [
            params.get("user_id") for name, params, *_ in self.client.calls
            if name == "banChatMember"
        ]
        self.assertNotIn(9999, banned)
        self.assertEqual(self.store.list_known_members(-1002), [1002])

    def test_archived_chat_does_not_remove_members(self):
        event_id = str(uuid4())
        self.store.bind(
            kind=ChatKind.EVENT, scope_id=event_id, telegram_chat_id=-2002,
            title="Рабочий чат", bot_id=10,
        )
        self.remember(-2002, 1002, 21)
        self.remember(-2002, 1003, 22)
        self.mark_archived(event_id, -2002)
        self.drop_member()
        rows = [row for row in self.reconciler.reconcile() if row["telegram_chat_id"] == -2002]
        self.assertTrue(rows)
        self.assertTrue(all(row["action"] == "keep" for row in rows))
        self.assertNotIn("banChatMember", [name for name, *_ in self.client.calls])
        self.assertNotIn("unbanChatMember", [name for name, *_ in self.client.calls])
        self.assertEqual(self.store.get_chat_archive(event_id)["status"], "archived")

    def test_pending_archive_blocks_member_removal(self):
        self.assert_blocking_archive_keeps_members("pending")

    def test_in_progress_archive_blocks_member_removal(self):
        self.assert_blocking_archive_keeps_members("in_progress")

    def test_partially_archived_archive_blocks_member_removal(self):
        self.assert_blocking_archive_keeps_members("partially_archived")

    def test_awaiting_operator_archive_blocks_member_removal(self):
        self.assert_blocking_archive_keeps_members("awaiting_operator")

    def test_archived_status_blocks_member_removal(self):
        self.assert_blocking_archive_keeps_members("archived")

    def test_failed_archive_does_not_block_reconciliation(self):
        self.remember(-1002, 1002, 1)
        self.remember(-1002, 10, 2)
        self.bind_coordination()
        self.remember(-1001, 1002, 3)
        self.remember(-1001, 10, 4)
        self.drop_member()
        event_id = str(uuid4())
        self.mark_archived(event_id, -1002, status="failed")
        self.assertFalse(self.store.archive_blocks_joins(-1002))
        rows = self.reconciler.reconcile()
        territory = [row for row in rows if row["telegram_chat_id"] == -1002]
        coordination = [row for row in rows if row["telegram_chat_id"] == -1001]
        self.assertEqual(len(territory), 1)
        self.assertEqual(territory[0]["telegram_user_id"], 1002)
        self.assertEqual(territory[0]["action"], "revoke")
        self.assertEqual(territory[0]["allowed"], 0)
        self.assertEqual(territory[0]["status"], "succeeded")
        self.assertEqual(coordination[0]["telegram_user_id"], 1002)
        self.assertEqual(coordination[0]["action"], "protect")
        self.assertEqual(coordination[0]["status"], "succeeded")
        self.assertEqual(self.user_ids_for("banChatMember"), [1002])
        self.assertEqual(self.user_ids_for("unbanChatMember"), [1002])
        self.assertIn(10, self.store.list_known_members(-1002))
        self.assertIn(1002, self.store.list_known_members(-1001))
        self.assertEqual(self.store.get_chat_archive(event_id)["status"], "failed")

    def test_missing_archive_row_is_not_treated_as_archived(self):
        self.remember(-1002, 1002, 1)
        self.drop_member()
        self.assertFalse(self.store.archive_blocks_joins(-1002))
        rows = self.reconciler.reconcile()
        self.assertEqual(rows[0]["action"], "revoke")
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 1)

    def test_bot_is_not_revoked_from_archived_or_active_chat(self):
        self.remember(-1002, 10, 31)
        self.remember(-1002, 1002, 32)
        self.drop_member()
        self.reconciler.reconcile()
        banned = [
            params.get("user_id") for name, params, *_ in self.client.calls
            if name == "banChatMember"
        ]
        self.assertNotIn(10, banned)
        self.assertIn(1002, banned)

    def test_error_in_one_chat_does_not_stop_another(self):
        self.store.bind(
            kind=ChatKind.COORDINATION, scope_id="", telegram_chat_id=-1001,
            title="Координация", bot_id=10,
        )
        self.remember(-1001, 1003, 41)
        self.remember(-1002, 1002, 42)
        self.drop_member()

        class BoomCoordination:
            def __init__(self, inner):
                self.inner = inner

            def can_access_sender(self, sender, kind, scope_id=""):
                if kind == ChatKind.COORDINATION:
                    raise RuntimeError("U2 unavailable")
                return self.inner.can_access_sender(sender, kind, scope_id)

        failing = MembershipReconciler(
            self.store, BoomCoordination(self.access), self.revocation, interval=0,
        )
        rows = failing.reconcile()
        by_chat = {row["telegram_chat_id"]: row for row in rows}
        self.assertEqual(by_chat[-1001]["action"], "skip")
        self.assertEqual(by_chat[-1001]["status"], "failed")
        self.assertEqual(by_chat[-1002]["action"], "revoke")
        self.assertEqual(by_chat[-1002]["status"], "succeeded")
        banned = [
            params.get("user_id") for name, params, *_ in self.client.calls
            if name == "banChatMember"
        ]
        self.assertEqual(banned, [1002])
        self.assertNotIn(10, banned)

    def test_coordination_chat_admin_is_protected(self):
        self.store.bind(
            kind="coordination", scope_id="", telegram_chat_id=-1001,
            title="Координация", bot_id=10,
        )
        self.remember(-1001, 1002, 11)
        self.client.results["getChatAdministrators"] = [
            {"status": "administrator", "user": {"id": 10, "is_bot": True}},
            {"status": "administrator", "user": {"id": 1002, "is_bot": False}},
        ]
        rows = [row for row in self.reconciler.reconcile() if row["telegram_chat_id"] == -1001]
        self.assertEqual(rows[0]["action"], "protect")
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertNotIn("banChatMember", [name for name, *_ in self.client.calls])

    def test_pending_and_failed_revocations_are_retried(self):
        self.remember(-1002, 1002, 1)
        self.drop_member()
        pending = self.store.begin_revocation(
            telegram_chat_id=-1002, telegram_user_id=1002, reason="stale",
        )
        self.assertEqual(pending["status"], "pending")
        self.client.results["banChatMember"] = TelegramError(500)
        with self.assertRaises(TelegramError):
            self.revocation.revoke(kind="territory", scope_id="kazan", telegram_user_id=1002, reason="x")
        self.assertEqual(self.store.latest_revocation(-1002, 1002)["status"], "failed")
        self.client.results["banChatMember"] = True
        rows = self.reconciler.reconcile()
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.store.latest_revocation(-1002, 1002)["status"], "succeeded")

    def test_maybe_run_is_idempotent_within_interval(self):
        self.remember(-1002, 1002, 1)
        self.drop_member()
        first = self.reconciler.maybe_run()
        second = self.reconciler.maybe_run()
        self.assertEqual(first[0]["status"], "succeeded")
        self.assertEqual(second, [])
        self.assertEqual(sum(name == "banChatMember" for name, *_ in self.client.calls), 1)

    def test_private_updates_still_work(self):
        self.remember(-1002, 1002, 1)
        self.drop_member()
        self.reconciler.reconcile()
        assistant = CaptureAssistant()
        recorder = RecordingClient({"sendMessage": True, "answerCallbackQuery": True, "editMessageText": True})
        client = TelegramClient("123:synthetic")
        client.call = recorder.call
        joins = JoinRequestHandler(self.store, self.access, self.bot)
        deliver_update(client, assistant, 10, {
            "update_id": 11,
            "message": {"message_id": 4, "from": {"id": 42, "is_bot": False},
                        "chat": {"id": 42, "type": "private"}, "text": "/start"},
        }, join_handler=joins)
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
        }, join_handler=joins)
        self.assertEqual(assistant.seen[1].callback, "token")
        self.assertEqual(Reply("ok").text, "ok")
        self.assertEqual(getsource(poll).count("getUpdates"), 1)
        self.assertIn("tick", signature(poll).parameters)
        self.assertNotIn("getUpdates", getsource(MembershipReconciler.reconcile))
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])

    def test_cli_reconcile_once_does_not_poll(self):
        client = admin_client()
        self.assertEqual(
            main(["--data-dir", str(self.root), "reconcile"], client=client),
            0,
        )
        self.assertNotIn("getUpdates", [name for name, *_ in client.calls])
