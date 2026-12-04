from datetime import date, datetime, timedelta, timezone
from inspect import getsource, signature
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from event_coordination.bot.__main__ import ReportCompletion
from event_coordination.bot.model import Chat, Reply
from event_coordination.bot.storage import BotStore
from event_coordination.bot.telegram import TelegramClient, TelegramError, deliver_update, poll, private_update
from event_coordination.chats.__main__ import main
from event_coordination.chats.archive import CLOSED_PERMISSIONS, ArchiveService, utc_stamp
from event_coordination.chats.directory import BoundChatDirectory
from event_coordination.chats.join_requests import JoinRequestHandler
from event_coordination.chats.reminders import chain_ticks
from event_coordination.chats.store import ChatStore
from event_coordination.chats.telegram import GroupBot
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatAccessService, ChatKind, U1EventMembership
from event_coordination.identity.directory import SQLiteIdentityDirectory
from event_coordination.identity.gateway import IdentityGateway
from event_coordination.identity.policy import AgePolicy
from event_coordination.identity.registration import RegistrationService
from event_coordination.identity.repository import IdentityRepository
from event_coordination.events import EventService
from event_coordination.storage import Store
from tests.test_chats_join_requests import CaptureAssistant, join_update
from tests.test_chats_telegram import RecordingClient

NOW = datetime(2030, 6, 2, 12, 0, tzinfo=timezone.utc)
COORDINATION = -1001
EVENT_CHAT = -2002
OTHER_EVENT_CHAT = -2003


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.errors = []
        self.results = {
            "getChat": {"type": "supergroup", "title": "Рабочий чат",
                        "invite_link": "https://t.me/+primary"},
            "getChatMember": {
                "status": "administrator", "user": {"id": 10},
                "can_invite_users": True, "can_restrict_members": True,
            },
            "revokeChatInviteLink": True,
            "declineChatJoinRequest": True,
            "setChatPermissions": True,
            "restrictChatMember": True,
            "createChatInviteLink": {
                "invite_link": "https://t.me/+fresh",
                "creates_join_request": True,
            },
            "approveChatJoinRequest": True,
        }

    def fail(self, *errors):
        self.errors.extend(errors)

    def call(self, method, params=None, *, timeout=15):
        params = params or {}
        self.calls.append((method, params, timeout))
        if self.errors:
            raise self.errors.pop(0)
        if method not in self.results:
            raise AssertionError(f"unexpected method {method}")
        value = self.results[method]
        if isinstance(value, Exception):
            raise value
        if method == "getChat":
            return {**value, "id": params.get("chat_id")}
        return value


class ChatArchiveTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = IdentityRepository(self.root / "identity.sqlite", age_policy=AgePolicy())
        policy = AdmissionPolicy(16, "v1", "v1", "v1")
        self.profiles = RegistrationService(self.repo)
        self.profiles.add_territory("kazan", "Tatarstan", "Kazan")
        self.profiles.add_direction("education", "Education")
        self.gateway = IdentityGateway(self.repo, policy=policy, review_enabled=True)
        self.pending(1001)
        BootstrapService(self.repo, policy=policy).initialize(1001, operator_ref="TEST", reason="Test")
        self.owner = self.pending(1002)
        self.helper = self.pending(1003)
        self.gateway.approve_registration(1001, target_id=self.owner, reason="Test")
        self.gateway.approve_registration(1001, target_id=self.helper, reason="Test")
        self.identities = SQLiteIdentityDirectory(self.repo)
        self.domain = Store(self.root / "events.sqlite")
        self.bot_store = BotStore(self.root / "bot.sqlite")
        self.events = EventService(self.domain, self.identities, self.bot_store)
        self.event_id = self.open_event("Local festival")
        self.store = ChatStore(self.root / "chats.sqlite")
        self.store.bind(
            kind=ChatKind.COORDINATION, scope_id="", telegram_chat_id=COORDINATION,
            title="Координация", bot_id=10,
        )
        self.store.bind(
            kind=ChatKind.EVENT, scope_id=self.event_id, telegram_chat_id=EVENT_CHAT,
            title="Рабочий чат", bot_id=10,
        )
        self.client = FakeTelegram()
        self.clock = Clock(NOW)
        self.bot = GroupBot(self.client)
        self.access = ChatAccessService(self.repo, event_member=U1EventMembership(self.domain))
        self.service = self.make_service()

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

    def make_service(self, **changes):
        params = dict(interval=60, clock=self.clock, retry_base_seconds=30)
        params.update(changes)
        return ArchiveService(
            self.store, self.bot_store, self.domain, GroupBot(self.client), **params,
        )

    def coordinator(self):
        return self.gateway.resolve_actor(1001)

    def open_event(self, title):
        proposed = self.events.propose(
            self.owner, f"proposal-{uuid4()}", title=title, place="Hall",
            starts_at="2030-06-01T12:00:00+03:00", territory_id="kazan",
            direction_id="education", purpose="Community", needed_help="Transport",
        )
        approved = self.events.approve(
            self.coordinator(), f"approve-{uuid4()}", proposed.resource_id,
            owner_id=self.owner, expected_version=proposed.version,
        )
        preparing = self.events.advance(
            self.owner, f"prepare-{uuid4()}", approved.resource_id, status="preparing",
            expected_version=approved.version,
        )
        ongoing = self.events.advance(
            self.owner, f"start-{uuid4()}", approved.resource_id, status="ongoing",
            expected_version=preparing.version,
        )
        return ongoing.resource_id

    def event_version(self, event_id=None):
        return self.events.get(self.owner, event_id or self.event_id)["version"]

    def save_report(self, event_id, body="Итоги проведены", report_id=None):
        report_id = report_id or str(uuid4())
        with self.bot_store.transaction() as db:
            BotStore.save_report(db, report_id, event_id, self.owner, body, [])
        return report_id

    def complete_and_deliver(self, event_id=None):
        event_id = event_id or self.event_id
        report_id = self.save_report(event_id)
        receipt = self.events.complete(
            self.owner, f"complete-{uuid4()}", event_id,
            expected_version=self.event_version(event_id),
        )
        row = self.store.ensure_report_delivery(
            event_id=event_id, outbox_message_id=f"outbox-{event_id}",
            coordination_chat_id=COORDINATION,
        )
        self.store.finish_report_delivery(
            row["id"], status="succeeded", telegram_message_id=701, attempted=True,
        )
        return report_id, receipt

    def methods(self):
        return [name for name, *_ in self.client.calls]

    def chat_ids_for(self, method):
        return [
            params.get("chat_id") for name, params, *_ in self.client.calls if name == method
        ]

    def test_archives_working_chat_after_report_delivery(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+stored")
        self.store.begin_join_request(
            update_id=21, telegram_chat_id=EVENT_CHAT, telegram_user_id=1003,
            allowed=True, decision="approve",
        )
        self.store.ensure_reminder_job(
            task_id="task-open", kind="overdue", recipient_id=self.helper,
            unique_key="overdue:task-open", due_at=utc_stamp(NOW),
            payload='{"event_id":"%s","title":"Arrange"}' % self.event_id,
        )
        sent = self.store.ensure_reminder_job(
            task_id="task-sent", kind="due_soon", recipient_id=self.helper,
            unique_key="due_soon:task-sent", due_at=utc_stamp(NOW),
            payload='{"event_id":"%s","title":"Done"}' % self.event_id,
        )
        self.store.finish_reminder_job(sent["id"], status="succeeded", succeeded=True, attempted=True)
        report_id, receipt = self.complete_and_deliver()
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")
        rows = self.service.run()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "archived")
        self.assertEqual(rows[0]["telegram_chat_id"], EVENT_CHAT)
        self.assertTrue(rows[0]["invites_revoked"])
        self.assertTrue(rows[0]["permissions_restricted"])
        self.assertTrue(rows[0]["pending_requests_processed"])
        self.assertTrue(rows[0]["reminders_stopped"])
        self.assertIn("revokeChatInviteLink", self.methods())
        self.assertIn("declineChatJoinRequest", self.methods())
        self.assertIn("setChatPermissions", self.methods())
        self.assertNotIn("deleteChatHistory", self.methods())
        self.assertNotIn("deleteMessage", self.methods())
        self.assertNotIn("banChatMember", self.methods())
        self.assertEqual(set(self.chat_ids_for("setChatPermissions")), {EVENT_CHAT})
        self.assertNotIn(COORDINATION, self.chat_ids_for("setChatPermissions"))
        self.assertNotIn(COORDINATION, self.chat_ids_for("revokeChatInviteLink"))
        permissions = self.client.calls[
            next(i for i, (name, *_ ) in enumerate(self.client.calls) if name == "setChatPermissions")
        ][1]["permissions"]
        self.assertFalse(permissions["can_send_messages"])
        self.assertFalse(permissions["can_invite_users"])
        self.assertEqual(self.store.get_reminder_job("overdue:task-open")["status"], "cancelled")
        self.assertEqual(self.store.get_reminder_job("due_soon:task-sent")["status"], "succeeded")
        evidence = self.service.get(self.event_id)
        self.assertEqual(evidence.report_id, report_id)
        self.assertTrue(evidence.report_delivered)
        self.assertTrue(evidence.chat_archived)
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")
        self.assertEqual(self.events.get(self.owner, self.event_id)["version"], receipt.version)
        archive = EventService(self.domain, self.identities, ReportCompletion(self.bot_store, self.service))
        archived = archive.archive(
            self.owner, "archive", self.event_id, expected_version=receipt.version,
        )
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "archived")
        self.assertEqual(archived.version, receipt.version + 1)

    def test_does_not_start_before_report_is_delivered(self):
        self.save_report(self.event_id)
        self.events.complete(
            self.owner, "complete", self.event_id, expected_version=self.event_version(),
        )
        self.assertEqual(self.service.run(), [])
        self.assertIsNone(self.store.get_chat_archive(self.event_id))
        self.assertEqual(self.client.calls, [])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_does_not_archive_without_working_chat_or_coordination(self):
        other_id = self.open_event("Without chat")
        self.complete_and_deliver(other_id)
        self.assertEqual(self.service.run(), [])
        self.assertIsNone(self.store.get_chat_archive(other_id))
        self.assertNotIn("setChatPermissions", self.methods())
        self.assertNotIn(COORDINATION, self.chat_ids_for("setChatPermissions"))

    def test_join_requests_are_declined_after_archive_starts(self):
        self.complete_and_deliver()
        self.service.run()
        handler = JoinRequestHandler(self.store, self.access, self.bot)
        record = handler.handle(join_update(update_id=40, chat_id=EVENT_CHAT, user_id=1002))
        self.assertEqual(record["decision"], "decline")
        self.assertEqual(record["status"], "succeeded")
        self.assertIn("declineChatJoinRequest", self.methods())
        self.assertNotIn("approveChatJoinRequest", self.methods())

    def test_join_url_is_not_issued_for_archived_chat(self):
        directory = BoundChatDirectory(self.store, self.access, self.bot)
        chat = Chat(kind=ChatKind.EVENT, scope_id=self.event_id, title="Рабочий чат")
        before = directory.join_url(1002, chat)
        self.assertEqual(before, "https://t.me/+fresh")
        self.complete_and_deliver()
        self.make_service().run()
        self.client.calls.clear()
        self.assertIsNone(directory.join_url(1002, chat))
        self.assertNotIn("createChatInviteLink", self.methods())

    def test_successful_invite_revoke_and_join_decline(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+stored")
        self.store.begin_join_request(
            update_id=21, telegram_chat_id=EVENT_CHAT, telegram_user_id=1003,
            allowed=True, decision="approve",
        )
        self.complete_and_deliver()
        row = self.service.run()[0]
        self.assertEqual(row["status"], "archived")
        self.assertTrue(row["invites_revoked"])
        self.assertTrue(row["pending_requests_processed"])
        self.assertTrue(self.service.get(self.event_id).chat_archived)
        self.assertIn("revokeChatInviteLink", self.methods())
        self.assertIn("declineChatJoinRequest", self.methods())

    def test_already_invalid_invite_is_treated_as_revoked(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+old")
        self.complete_and_deliver()
        self.client.results["revokeChatInviteLink"] = TelegramError(
            400, description="Bad Request: INVITE_HASH_EXPIRED",
        )
        row = self.service.run()[0]
        self.assertEqual(row["status"], "archived")
        self.assertTrue(row["invites_revoked"])
        self.assertTrue(self.service.get(self.event_id).chat_archived)

    def test_already_gone_join_request_is_treated_as_processed(self):
        self.store.begin_join_request(
            update_id=21, telegram_chat_id=EVENT_CHAT, telegram_user_id=1003,
            allowed=True, decision="approve",
        )
        self.complete_and_deliver()
        self.client.results["declineChatJoinRequest"] = TelegramError(
            400, description="Bad Request: HIDE_REQUESTER_MISSING",
        )
        row = self.service.run()[0]
        self.assertEqual(row["status"], "archived")
        self.assertTrue(row["pending_requests_processed"])
        self.assertTrue(self.service.get(self.event_id).chat_archived)

    def test_unknown_http_400_on_invite_revoke_is_not_archived(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+old")
        self.complete_and_deliver()
        self.client.results["revokeChatInviteLink"] = TelegramError(
            400, description="Bad Request: unexpected",
        )
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["invites_revoked"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)
        self.assertNotIn("setChatPermissions", self.methods())

    def test_unknown_http_400_on_join_decline_is_not_archived(self):
        self.store.begin_join_request(
            update_id=21, telegram_chat_id=EVENT_CHAT, telegram_user_id=1003,
            allowed=True, decision="approve",
        )
        self.complete_and_deliver()
        self.client.results["declineChatJoinRequest"] = TelegramError(
            400, description="Bad Request: mystery",
        )
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertTrue(row["invites_revoked"])
        self.assertFalse(row["pending_requests_processed"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)
        self.assertNotIn("setChatPermissions", self.methods())

    def test_http_403_on_invite_revoke_awaits_operator(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+old")
        self.complete_and_deliver()
        self.client.results["revokeChatInviteLink"] = TelegramError(403)
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["invites_revoked"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_http_403_on_join_decline_awaits_operator(self):
        self.store.begin_join_request(
            update_id=21, telegram_chat_id=EVENT_CHAT, telegram_user_id=1003,
            allowed=True, decision="approve",
        )
        self.complete_and_deliver()
        self.client.results["declineChatJoinRequest"] = TelegramError(403)
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertTrue(row["invites_revoked"])
        self.assertFalse(row["pending_requests_processed"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_unknown_invite_error_does_not_repeat_after_flagged_revoke(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+stored")
        self.store.begin_join_request(
            update_id=21, telegram_chat_id=EVENT_CHAT, telegram_user_id=1003,
            allowed=True, decision="approve",
        )
        self.complete_and_deliver()
        self.client.results["declineChatJoinRequest"] = TelegramError(
            400, description="Bad Request: mystery",
        )
        first = self.service.run()[0]
        self.assertEqual(first["status"], "awaiting_operator")
        self.assertTrue(first["invites_revoked"])
        self.assertFalse(first["pending_requests_processed"])
        revoke_count = sum(name == "revokeChatInviteLink" for name in self.methods())
        self.assertGreater(revoke_count, 0)
        self.clock.value = datetime.fromisoformat(first["next_attempt_at"])
        retried = self.make_service().run()[0]
        self.assertEqual(retried["status"], "awaiting_operator")
        self.assertTrue(retried["invites_revoked"])
        self.assertEqual(sum(name == "revokeChatInviteLink" for name in self.methods()), revoke_count)
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_missing_restrict_rights_wait_for_operator(self):
        self.complete_and_deliver()
        self.client.results["getChatMember"] = {
            "status": "administrator", "user": {"id": 10},
            "can_invite_users": True, "can_restrict_members": False,
        }
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertNotIn("setChatPermissions", self.methods())
        self.assertFalse(self.service.get(self.event_id).chat_archived)
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")

    def test_http_429_retries_without_repeating_done_steps(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+stored")
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(429, retry_after=15)
        failed = self.service.run()[0]
        self.assertEqual(failed["status"], "partially_archived")
        self.assertTrue(failed["invites_revoked"])
        self.assertFalse(failed["permissions_restricted"])
        self.assertEqual(failed["next_attempt_at"], utc_stamp(NOW + timedelta(seconds=15)))
        self.assertEqual(sum(name == "revokeChatInviteLink" for name in self.methods()), 2)
        self.client.results["setChatPermissions"] = True
        self.assertEqual(self.make_service().run(), [])
        self.clock.value = NOW + timedelta(seconds=15)
        retried = self.make_service().run()[0]
        self.assertEqual(retried["status"], "archived")
        self.assertEqual(retried["id"], failed["id"])
        self.assertEqual(sum(name == "revokeChatInviteLink" for name in self.methods()), 2)
        self.assertEqual(sum(name == "setChatPermissions" for name in self.methods()), 2)

    def test_one_event_error_does_not_block_another(self):
        other_id = self.open_event("Second festival")
        self.store.bind(
            kind=ChatKind.EVENT, scope_id=other_id, telegram_chat_id=OTHER_EVENT_CHAT,
            title="Другой чат", bot_id=10,
        )
        self.complete_and_deliver(self.event_id)
        self.complete_and_deliver(other_id)
        self.client.fail(TelegramError(500))
        rows = self.service.run()
        statuses = {row["event_id"]: row["status"] for row in rows}
        self.assertIn(statuses[self.event_id], {"failed", "partially_archived"})
        self.assertEqual(statuses[other_id], "archived")
        self.assertTrue(self.service.get(other_id).chat_archived)
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_restart_does_not_repeat_archived_chat(self):
        self.complete_and_deliver()
        first = self.service.run()[0]
        self.assertEqual(first["status"], "archived")
        again = self.make_service().run()
        self.assertEqual(again, [])
        self.assertEqual(sum(name == "setChatPermissions" for name in self.methods()), 1)

    def test_private_updates_and_single_get_updates(self):
        self.complete_and_deliver()
        self.service.run()
        assistant = CaptureAssistant()
        recorder = RecordingClient({
            "sendMessage": True, "answerCallbackQuery": True, "editMessageText": True,
        })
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
        self.assertEqual(Reply("ok").text, "ok")
        self.assertEqual(getsource(poll).count("getUpdates"), 1)
        self.assertIn("tick", signature(poll).parameters)
        self.assertNotIn("getUpdates", getsource(ArchiveService))
        self.assertNotIn("getUpdates", getsource(ArchiveService.run))
        self.assertNotIn("deleteChatHistory", getsource(ArchiveService))
        seen = []
        chain_ticks(lambda: seen.append(1), self.service.maybe_run, None)()
        self.assertEqual(seen, [1])

    def test_cli_archive_chats_does_not_poll(self):
        self.complete_and_deliver()
        self.assertEqual(
            main(["--data-dir", str(self.root), "archive-chats"], client=self.client),
            0,
        )
        self.assertNotIn("getUpdates", self.methods())
        self.assertEqual(self.store.get_chat_archive(self.event_id)["status"], "archived")

    def test_successful_set_chat_permissions_is_confirmed(self):
        self.complete_and_deliver()
        row = self.service.run()[0]
        self.assertEqual(row["status"], "archived")
        self.assertTrue(row["permissions_restricted"])
        self.assertTrue(self.service.get(self.event_id).chat_archived)
        self.assertIn("setChatPermissions", self.methods())

    def test_chat_not_modified_without_closed_permissions_is_not_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: CHAT_NOT_MODIFIED",
        )
        self.client.results["getChat"] = {
            "type": "supergroup", "title": "Рабочий чат",
            "invite_link": "https://t.me/+primary",
            "permissions": {"can_send_messages": True},
        }
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")

    def test_chat_not_modified_confirmed_closed_is_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: CHAT_NOT_MODIFIED",
        )
        self.client.results["getChat"] = {
            "type": "supergroup", "title": "Рабочий чат",
            "invite_link": "https://t.me/+primary",
            "permissions": dict(CLOSED_PERMISSIONS),
        }
        row = self.service.run()[0]
        self.assertEqual(row["status"], "archived")
        self.assertTrue(row["permissions_restricted"])
        self.assertTrue(self.service.get(self.event_id).chat_archived)

    def test_chat_not_modified_partial_restrictions_are_not_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: CHAT_NOT_MODIFIED",
        )
        permissions = dict(CLOSED_PERMISSIONS)
        permissions["can_invite_users"] = True
        self.client.results["getChat"] = {
            "type": "supergroup", "title": "Рабочий чат",
            "invite_link": "https://t.me/+primary",
            "permissions": permissions,
        }
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_chat_not_modified_missing_permissions_is_not_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: CHAT_NOT_MODIFIED",
        )
        self.client.results["getChat"] = {
            "type": "supergroup", "title": "Рабочий чат",
            "invite_link": "https://t.me/+primary",
        }
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_chat_not_modified_unexpected_permission_values_are_not_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: CHAT_NOT_MODIFIED",
        )
        permissions = dict(CLOSED_PERMISSIONS)
        permissions["can_send_messages"] = 0
        self.client.results["getChat"] = {
            "type": "supergroup", "title": "Рабочий чат",
            "invite_link": "https://t.me/+primary",
            "permissions": permissions,
        }
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_chat_not_modified_unreadable_chat_is_not_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: CHAT_NOT_MODIFIED",
        )

        def get_chat_then_fail(method, params=None, *, timeout=15):
            if method == "setChatPermissions":
                self.client.calls.append((method, params or {}, timeout))
                raise TelegramError(400, description="Bad Request: CHAT_NOT_MODIFIED")
            if method == "getChat" and any(name == "setChatPermissions" for name, *_ in self.client.calls):
                self.client.calls.append((method, params or {}, timeout))
                raise TelegramError(400, description="Bad Request: chat unavailable")
            return FakeTelegram.call(self.client, method, params, timeout=timeout)

        self.client.call = get_chat_then_fail
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_unsupported_permissions_parameter_is_not_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: can't parse JSON",
        )
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_unknown_http_400_is_not_success(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: unexpected",
        )
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_http_403_awaits_operator(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(403)
        row = self.service.run()[0]
        self.assertEqual(row["status"], "awaiting_operator")
        self.assertFalse(row["permissions_restricted"])
        self.assertFalse(self.service.get(self.event_id).chat_archived)
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")

    def test_failed_restrict_does_not_repeat_done_steps(self):
        self.store.record_invite_link(EVENT_CHAT, "https://t.me/+stored")
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(
            400, description="Bad Request: can't parse JSON",
        )
        first = self.service.run()[0]
        self.assertEqual(first["status"], "awaiting_operator")
        self.assertTrue(first["invites_revoked"])
        self.assertFalse(first["permissions_restricted"])
        revoke_count = sum(name == "revokeChatInviteLink" for name in self.methods())
        self.assertGreater(revoke_count, 0)
        self.clock.value = datetime.fromisoformat(first["next_attempt_at"])
        retried = self.make_service().run()[0]
        self.assertEqual(retried["status"], "awaiting_operator")
        self.assertTrue(retried["invites_revoked"])
        self.assertFalse(retried["permissions_restricted"])
        self.assertEqual(sum(name == "revokeChatInviteLink" for name in self.methods()), revoke_count)
        self.assertFalse(self.service.get(self.event_id).chat_archived)

    def test_restart_does_not_archive_unconfirmed_restrict(self):
        self.complete_and_deliver()
        self.client.results["setChatPermissions"] = TelegramError(400, description="mystery")
        first = self.service.run()[0]
        self.assertEqual(first["status"], "awaiting_operator")
        self.assertFalse(self.service.get(self.event_id).chat_archived)
        restarted = self.make_service()
        self.clock.value = datetime.fromisoformat(first["next_attempt_at"])
        again = restarted.run()[0]
        self.assertEqual(again["status"], "awaiting_operator")
        self.assertFalse(again["permissions_restricted"])
        self.assertFalse(restarted.get(self.event_id).chat_archived)
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")
