from datetime import date, datetime, timedelta, timezone
from inspect import getsource, signature
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from event_coordination.bot.model import Reply
from event_coordination.bot.telegram import TelegramClient, TelegramError, deliver_update, poll, private_update
from event_coordination.chats.__main__ import main
from event_coordination.chats.join_requests import JoinRequestHandler
from event_coordination.chats.reminders import ReminderPolicy, ReminderScheduler, chain_ticks, utc_stamp
from event_coordination.chats.store import ChatStore
from event_coordination.chats.telegram import GroupBot
from event_coordination.contracts import CompletionEvidence
from event_coordination.events import EventService
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatAccessService, U1EventMembership
from event_coordination.identity.directory import SQLiteIdentityDirectory
from event_coordination.identity.gateway import IdentityGateway
from event_coordination.identity.policy import AgePolicy
from event_coordination.identity.registration import RegistrationService
from event_coordination.identity.repository import IdentityRepository
from event_coordination.participation import ParticipationService
from event_coordination.storage import Store, emit
from event_coordination.tasks import TaskService
from tests.test_chats_join_requests import CaptureAssistant
from tests.test_chats_telegram import RecordingClient

DUE = datetime(2030, 5, 31, 13, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class Reports:
    def __init__(self):
        self.evidence = CompletionEvidence(
            report_id="report-1", report_delivered=True, chat_archived=True,
        )

    def get(self, event_id):
        return self.evidence


class ReminderSchedulerTest(TestCase):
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
        self.reports = Reports()
        self.events = EventService(self.domain, self.identities, self.reports)
        self.members = ParticipationService(self.domain, self.identities)
        self.tasks = TaskService(self.domain, self.identities)
        proposed = self.events.propose(
            self.owner, "proposal", title="Local festival", place="Hall",
            starts_at="2030-06-01T12:00:00+03:00", territory_id="kazan",
            direction_id="education", purpose="Community", needed_help="Transport",
        )
        approved = self.events.approve(
            self.gateway.resolve_actor(1001), "approve", proposed.resource_id,
            owner_id=self.owner, expected_version=proposed.version,
        )
        self.event_id = approved.resource_id
        invited = self.members.invite(
            self.owner, "invite", self.event_id, user_id=self.helper, expected_version=approved.version,
        )
        joined = self.members.request_join(
            self.helper, "accept", self.event_id, expected_version=invited.version,
        )
        assigned = self.tasks.assign(
            self.owner, "task", self.event_id, title="Arrange transport",
            assignee_id=self.helper, due_at="2030-05-31T16:00:00+03:00",
            expected_version=joined.version,
        )
        self.task_id = assigned.resource_id
        self.store = ChatStore(self.root / "chats.sqlite")
        self.client = RecordingClient({"sendMessage": True})
        self.clock = Clock(DUE - timedelta(hours=24))
        self.scheduler = self.make_scheduler()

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

    def make_scheduler(self, **changes):
        params = dict(
            policy=ReminderPolicy(), interval=60, clock=self.clock,
            event_member=U1EventMembership(self.domain),
        )
        params.update(changes)
        return ReminderScheduler(
            self.store, self.domain, self.identities, self.profiles, self.client, **params,
        )

    def event_version(self):
        return self.events.get(self.owner, self.event_id)["version"]

    def sent_to(self):
        return [
            params.get("chat_id") for name, params, *_ in self.client.calls
            if name == "sendMessage"
        ]

    def test_due_soon_24_hours_before_deadline(self):
        rows = self.scheduler.run()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "due_soon")
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.sent_to(), [1003])
        self.assertIn("Arrange transport", self.client.calls[0][1]["text"])
        self.assertGreater(self.client.calls[0][1]["chat_id"], 0)
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])

    def test_late_due_soon_after_downtime_before_deadline(self):
        self.clock.value = DUE - timedelta(hours=48)
        self.assertEqual(self.scheduler.run(), [])
        self.clock.value = DUE - timedelta(hours=1)
        rows = self.make_scheduler().run()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "due_soon")
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.sent_to(), [1003])
        self.client.calls.clear()
        again = self.make_scheduler().run()
        self.assertEqual(again, [])
        self.assertEqual(self.client.calls, [])

    def test_due_soon_is_not_sent_after_deadline(self):
        self.clock.value = DUE - timedelta(hours=48)
        self.assertEqual(self.scheduler.run(), [])
        self.clock.value = DUE
        rows = self.make_scheduler().run()
        kinds = [row["kind"] for row in rows]
        self.assertIn("overdue", kinds)
        self.assertNotIn("due_soon", kinds)
        self.assertEqual(self.sent_to(), [1003])

    def test_pending_due_soon_is_cancelled_once_overdue(self):
        self.store.ensure_reminder_job(
            task_id=self.task_id, kind="due_soon", recipient_id=self.helper,
            unique_key=f"due_soon:{self.task_id}:{self.helper}",
            due_at=utc_stamp(DUE - timedelta(hours=24)),
            payload="{}",
        )
        self.clock.value = DUE
        rows = self.scheduler.run()
        statuses = {row["kind"]: row["status"] for row in rows}
        self.assertEqual(statuses.get("due_soon"), "cancelled")
        self.assertEqual(statuses.get("overdue"), "succeeded")
        texts = [params.get("text") or "" for name, params, *_ in self.client.calls if name == "sendMessage"]
        self.assertTrue(any("истёк" in text for text in texts))
        self.assertFalse(any("нужно выполнить до" in text for text in texts))

    def test_utc_window_ignores_local_offset(self):
        self.clock.value = datetime(2030, 5, 30, 15, 0, tzinfo=timezone(timedelta(hours=3)))
        self.assertEqual(self.scheduler.run(), [])
        self.clock.value = datetime(2030, 5, 30, 16, 0, tzinfo=timezone(timedelta(hours=3)))
        rows = self.scheduler.run()
        self.assertEqual(rows[0]["kind"], "due_soon")
        self.assertEqual(self.sent_to(), [1003])

    def test_overdue_notifies_assignee(self):
        self.clock.value = DUE
        rows = self.scheduler.run()
        kinds = [row["kind"] for row in rows]
        self.assertIn("overdue", kinds)
        self.assertNotIn("owner_overdue", kinds)
        self.assertEqual(self.sent_to(), [1003])

    def test_owner_overdue_repeats_every_12_hours(self):
        self.clock.value = DUE + timedelta(hours=12)
        rows = self.scheduler.run()
        kinds = {row["kind"] for row in rows}
        self.assertEqual(kinds, {"overdue", "owner_overdue"})
        self.assertEqual(self.sent_to(), [1003, 1002])
        self.client.calls.clear()
        self.clock.value = DUE + timedelta(hours=12, minutes=1)
        self.assertEqual(self.scheduler.run(), [])
        self.clock.value = DUE + timedelta(hours=24)
        again = self.scheduler.run()
        self.assertEqual([row["kind"] for row in again], ["owner_overdue"])
        self.assertEqual(self.sent_to(), [1002])

    def test_help_request_notifies_owner_privately(self):
        self.tasks.set_status(
            self.helper, "help", self.task_id, status="needs_help",
            note="Need a second driver", expected_version=1,
        )
        self.clock.value = DUE - timedelta(days=2)
        rows = [row for row in self.scheduler.run() if row["kind"] == "help"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.sent_to(), [1002])
        self.assertIn("Need a second driver", self.client.calls[0][1]["text"])
        self.assertFalse(any(
            message["topic"] == "task.help_requested"
            for message in self.domain.pending_messages()
        ))

    def test_help_requested_beyond_100_unrelated_outbox(self):
        with self.domain.transaction(write=True) as db:
            for index in range(120):
                emit(db, "event.advanced", self.event_id, {
                    "audience": "event_sync", "index": index,
                })
        self.tasks.set_status(
            self.helper, "help", self.task_id, status="needs_help",
            note="Need a second driver", expected_version=1,
        )
        prefix = self.domain.pending_messages()
        self.assertEqual(len(prefix), 100)
        self.assertFalse(any(message["topic"] == "task.help_requested" for message in prefix))
        self.clock.value = DUE - timedelta(days=2)
        rows = [row for row in self.scheduler.run() if row["kind"] == "help"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.sent_to(), [1002])
        self.assertFalse(any(
            message["topic"] == "task.help_requested"
            for message in self.domain.pending_adapter_messages()
        ))
        self.assertTrue(any(
            message["topic"] == "event.advanced"
            for message in self.domain.pending_messages()
        ))

    def test_api_error_retries_without_duplicate_success(self):
        self.client.results["sendMessage"] = TelegramError(500)
        failed = self.scheduler.run()
        self.assertEqual(failed[0]["status"], "failed")
        self.client.results["sendMessage"] = True
        self.clock.value = datetime.fromisoformat(failed[0]["next_attempt_at"])
        retried = self.make_scheduler().run()
        self.assertEqual(retried[0]["status"], "succeeded")
        self.assertEqual(sum(name == "sendMessage" for name, *_ in self.client.calls), 2)
        self.make_scheduler().run()
        self.assertEqual(sum(name == "sendMessage" for name, *_ in self.client.calls), 2)

    def test_http_429_uses_retry_after(self):
        self.client.results["sendMessage"] = TelegramError(429, retry_after=42)
        failed = self.scheduler.run()
        self.assertEqual(failed[0]["status"], "failed")
        expected = utc_stamp(self.clock.value + timedelta(seconds=42))
        self.assertEqual(failed[0]["next_attempt_at"], expected)
        self.client.results["sendMessage"] = True
        self.assertEqual(self.make_scheduler().run(), [])
        self.clock.value = self.clock.value + timedelta(seconds=42)
        self.assertEqual(self.make_scheduler().run()[0]["status"], "succeeded")

    def test_done_task_is_not_reminded(self):
        self.tasks.set_status(self.helper, "done", self.task_id, status="done", expected_version=1)
        self.assertEqual(self.scheduler.run(), [])
        self.assertEqual(self.client.calls, [])

    def test_cancelled_task_is_not_reminded(self):
        self.tasks.cancel(
            self.owner, "cancel-task", self.task_id, reason="No longer needed", expected_version=1,
        )
        self.assertEqual(self.scheduler.run(), [])
        self.assertEqual(self.client.calls, [])

    def test_completed_and_archived_event_stop_reminders(self):
        self.scheduler.run()
        self.client.calls.clear()
        preparing = self.events.advance(
            self.owner, "prepare", self.event_id, status="preparing", expected_version=self.event_version(),
        )
        ongoing = self.events.advance(
            self.owner, "start", self.event_id, status="ongoing", expected_version=preparing.version,
        )
        completed = self.events.complete(
            self.owner, "complete", self.event_id, expected_version=ongoing.version,
            cancel_remaining_reason="Closed with the report",
        )
        self.clock.value = DUE
        self.assertEqual(self.make_scheduler().run(), [])
        self.events.archive(
            self.owner, "archive", self.event_id, expected_version=completed.version,
        )
        self.assertEqual(self.make_scheduler().run(), [])
        self.assertEqual(self.client.calls, [])

    def test_missing_due_date_creates_no_job(self):
        with self.domain.transaction(write=True) as db:
            db.execute("UPDATE tasks SET due_at='' WHERE id=?", (self.task_id,))
        self.assertEqual(self.scheduler.run(), [])
        self.assertIsNone(self.store.get_reminder_job(f"due_soon:{self.task_id}:{self.helper}"))

    def test_unavailable_user_is_not_notified(self):
        self.gateway.revoke_access(1001, target_id=self.helper, reason="Left the project")
        self.assertEqual(self.scheduler.run()[0]["status"], "cancelled")
        self.assertEqual(self.client.calls, [])

    def test_config_thresholds_are_not_hardcoded(self):
        self.clock.value = DUE - timedelta(hours=25)
        self.assertEqual(self.scheduler.run(), [])
        custom = self.make_scheduler(policy=ReminderPolicy(due_soon_hours=30, owner_repeat_hours=6))
        self.assertEqual(custom.run()[0]["kind"], "due_soon")

    def test_private_updates_and_single_get_updates(self):
        self.scheduler.run()
        assistant = CaptureAssistant()
        recorder = RecordingClient({"sendMessage": True, "answerCallbackQuery": True, "editMessageText": True})
        client = TelegramClient("123:synthetic")
        client.call = recorder.call
        joins = JoinRequestHandler(self.store, ChatAccessService(self.repo, event_member=U1EventMembership(self.domain)), GroupBot(self.client))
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
        self.assertNotIn("getUpdates", getsource(ReminderScheduler.run))
        seen = []
        chain_ticks(lambda: seen.append(1), None, lambda: seen.append(2))()
        self.assertEqual(seen, [1, 2])
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])

    def test_cli_remind_does_not_poll(self):
        self.assertEqual(
            main(["--data-dir", str(self.root), "remind"], client=self.client),
            0,
        )
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])
