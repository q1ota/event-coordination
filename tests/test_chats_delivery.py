import sqlite3
from datetime import date, datetime, timedelta, timezone
from inspect import getsource, signature
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from event_coordination.bot.__main__ import ReportCompletion
from event_coordination.bot.model import Reply
from event_coordination.bot.storage import BotStore
from event_coordination.bot.telegram import TelegramClient, TelegramError, deliver_update, poll, private_update
from event_coordination.chats.__main__ import main
from event_coordination.chats.delivery import ReportDeliveryService, utc_stamp
from event_coordination.chats.directory import BoundChatDirectory
from event_coordination.chats.join_requests import JoinRequestHandler
from event_coordination.chats.reminders import chain_ticks
from event_coordination.chats.store import ChatStore, _migrate_report_deliveries
from event_coordination.chats.telegram import GroupBot
from event_coordination.errors import Conflict
from event_coordination.events import EventService
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatAccessService, ChatKind, U1EventMembership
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
        self._next_id = 700
        self._errors = []
        self._crash_at = None
        self.on_call = None

    def fail(self, *errors):
        self._errors.extend(errors)

    def crash_at(self, index):
        self._crash_at = index

    def call(self, method, params=None, *, timeout=15):
        if self.on_call is not None:
            self.on_call(method, params or {})
        self.calls.append((method, params or {}, timeout))
        if self._crash_at is not None and len(self.calls) == self._crash_at + 1:
            raise RuntimeError("simulated crash")
        if self._errors:
            raise self._errors.pop(0)
        if method in {"sendMessage", "sendPhoto"}:
            self._next_id += 1
            return {"message_id": self._next_id, "chat": {"id": (params or {}).get("chat_id")}}
        raise AssertionError(f"unexpected method {method}")


class ReportDeliveryTest(TestCase):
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
        self.members = ParticipationService(self.domain, self.identities)
        self.tasks = TaskService(self.domain, self.identities)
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
        return ReportDeliveryService(
            self.store, self.bot_store, self.domain, self.client, **params,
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

    def save_report(self, event_id, body, photos=None, report_id=None):
        report_id = report_id or str(uuid4())
        with self.bot_store.transaction() as db:
            BotStore.save_report(db, report_id, event_id, self.owner, body, photos or [])
        return report_id

    def complete_event(self, event_id=None, *, body="Итоги проведены", photos=None, cancel_reason=None):
        event_id = event_id or self.event_id
        report_id = self.save_report(event_id, body, photos)
        receipt = self.events.complete(
            self.owner, f"complete-{uuid4()}", event_id,
            expected_version=self.event_version(event_id),
            cancel_remaining_reason=cancel_reason,
        )
        return report_id, receipt

    def sent_methods(self):
        return [name for name, *_ in self.client.calls]

    def sent_chat_ids(self):
        return [params.get("chat_id") for _, params, *_ in self.client.calls]

    def pending_topics(self):
        return [message["topic"] for message in self.domain.pending_messages()]

    def fill_unrelated_outbox(self, count=120):
        with self.domain.transaction(write=True) as db:
            for index in range(count):
                emit(db, "event.advanced", self.event_id, {
                    "audience": "event_sync", "index": index,
                })

    def unacked(self, topic, audience=None):
        with self.domain.transaction() as db:
            if audience is None:
                rows = db.execute(
                    "SELECT acknowledged_at FROM outbox WHERE topic=?",
                    (topic,),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT acknowledged_at FROM outbox
                       WHERE topic=? AND json_extract(payload, '$.audience')=?""",
                    (topic, audience),
                ).fetchall()
        return [row["acknowledged_at"] is None for row in rows]

    def test_sends_text_report_to_coordination_chat(self):
        self.complete_event(body="Подготовили площадку и провели фестиваль")
        rows = self.service.run()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.sent_methods(), ["sendMessage"])
        params = self.client.calls[0][1]
        self.assertEqual(params["chat_id"], COORDINATION)
        self.assertIn("Local festival", params["text"])
        self.assertIn("Подготовили площадку и провели фестиваль", params["text"])
        self.assertNotIn(EVENT_CHAT, self.sent_chat_ids())
        self.assertFalse(any(chat_id > 0 for chat_id in self.sent_chat_ids()))
        self.assertNotIn("event.completed", self.pending_topics())

    def test_sends_photo_report_via_send_photo(self):
        self.complete_event(body="Фото с площадки", photos=["AgAC-report-file"])
        rows = self.service.run()
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.sent_methods(), ["sendPhoto"])
        params = self.client.calls[0][1]
        self.assertEqual(params["chat_id"], COORDINATION)
        self.assertEqual(params["photo"], "AgAC-report-file")
        self.assertIn("Фото с площадки", params["caption"])
        self.assertNotIn("sendMessage", self.sent_methods())

    def test_does_not_send_to_private_or_event_chats(self):
        self.complete_event()
        self.service.run()
        self.assertEqual(self.sent_chat_ids(), [COORDINATION])
        self.assertNotIn(1002, self.sent_chat_ids())
        self.assertNotIn(1003, self.sent_chat_ids())
        self.assertNotIn(EVENT_CHAT, self.sent_chat_ids())

    def test_does_not_send_task_changed_to_coordination(self):
        invited = self.members.invite(
            self.owner, "invite", self.event_id, user_id=self.helper,
            expected_version=self.event_version(),
        )
        joined = self.members.request_join(
            self.helper, "accept", self.event_id, expected_version=invited.version,
        )
        assigned = self.tasks.assign(
            self.owner, "task", self.event_id, title="Arrange transport",
            assignee_id=self.helper, due_at="2030-05-31T16:00:00+03:00",
            expected_version=joined.version,
        )
        self.complete_event(cancel_reason="Closed with the report")
        self.assertIn("task.changed", self.pending_topics())
        self.service.run()
        texts = [params.get("text") or params.get("caption") or "" for _, params, *_ in self.client.calls]
        self.assertTrue(all("Arrange transport" not in text for text in texts))
        self.assertIn("task.changed", self.pending_topics())
        self.assertNotIn("event.completed", self.pending_topics())
        self.assertEqual(self.sent_chat_ids(), [COORDINATION])
        self.assertEqual(self.tasks.get(self.helper, assigned.resource_id)["status"], "cancelled")

    def test_missing_report_retries_and_keeps_outbox(self):
        with self.domain.transaction(write=True) as db:
            emit(db, "event.completed", self.event_id, {
                "audience": "report_delivery", "report_id": "future-report",
            })
        rows = self.service.run()
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["last_error"], "report not saved")
        self.assertEqual(self.client.calls, [])
        self.assertIn("event.completed", self.pending_topics())
        self.save_report(self.event_id, "Поздний отчёт", report_id="future-report")
        self.clock.value = datetime.fromisoformat(rows[0]["next_attempt_at"])
        retried = self.make_service().run()
        self.assertEqual(retried[0]["status"], "succeeded")
        self.assertNotIn("event.completed", self.pending_topics())

    def test_http_429_uses_retry_after(self):
        self.complete_event()
        self.client.fail(TelegramError(429, retry_after=42))
        failed = self.service.run()
        self.assertEqual(failed[0]["status"], "failed")
        self.assertEqual(failed[0]["next_attempt_at"], utc_stamp(NOW + timedelta(seconds=42)))
        self.assertIn("event.completed", self.pending_topics())
        self.assertEqual(self.make_service().run(), [])
        self.clock.value = NOW + timedelta(seconds=42)
        retried = self.make_service().run()
        self.assertEqual(retried[0]["status"], "succeeded")
        self.assertEqual(retried[0]["telegram_message_id"], 701)

    def test_transient_telegram_error_retries(self):
        self.complete_event()
        self.client.fail(TelegramError(500))
        failed = self.service.run()
        self.assertEqual(failed[0]["status"], "failed")
        self.assertIn("event.completed", self.pending_topics())
        self.clock.value = datetime.fromisoformat(failed[0]["next_attempt_at"])
        retried = self.make_service().run()
        self.assertEqual(retried[0]["status"], "succeeded")
        self.assertEqual(sum(name == "sendMessage" for name in self.sent_methods()), 2)

    def test_one_event_error_does_not_block_another(self):
        other_id = self.open_event("Second festival")
        self.store.bind(
            kind=ChatKind.EVENT, scope_id=other_id, telegram_chat_id=OTHER_EVENT_CHAT,
            title="Чужой рабочий чат", bot_id=10,
        )
        first_id, _ = self.complete_event(self.event_id, body="Первый отчёт")
        self.complete_event(other_id, body="Второй отчёт")
        self.client.fail(TelegramError(500))
        rows = self.service.run()
        statuses = {row["event_id"]: row["status"] for row in rows}
        self.assertEqual(statuses[self.event_id], "failed")
        self.assertEqual(statuses[other_id], "succeeded")
        self.assertTrue(all(chat_id == COORDINATION for chat_id in self.sent_chat_ids()))
        self.assertNotIn(EVENT_CHAT, self.sent_chat_ids())
        self.assertNotIn(OTHER_EVENT_CHAT, self.sent_chat_ids())
        self.assertTrue(any("Второй отчёт" in (params.get("text") or "") for _, params, *_ in self.client.calls))
        evidence = self.service.get(other_id)
        self.assertTrue(evidence.report_delivered)
        self.assertFalse(self.service.get(self.event_id).report_delivered)
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")
        self.assertIsNotNone(first_id)

    def test_does_not_resend_after_confirmed_delivery(self):
        self.complete_event()
        first = self.service.run()
        self.assertEqual(first[0]["status"], "succeeded")
        self.assertEqual(len(self.client.calls), 1)
        again = self.make_service().run()
        self.assertEqual(again, [])
        self.assertEqual(len(self.client.calls), 1)

    def test_restart_resumes_without_duplicate_send(self):
        self.complete_event()
        self.client.fail(TelegramError(500))
        failed = self.service.run()
        self.assertEqual(failed[0]["status"], "failed")
        restarted = self.make_service()
        self.clock.value = datetime.fromisoformat(failed[0]["next_attempt_at"])
        succeeded = restarted.run()
        self.assertEqual(succeeded[0]["status"], "succeeded")
        self.assertEqual(succeeded[0]["id"], failed[0]["id"])
        third = self.make_service().run()
        self.assertEqual(third, [])
        self.assertEqual(sum(name == "sendMessage" for name in self.sent_methods()), 2)

    def test_stores_telegram_message_id(self):
        self.complete_event()
        row = self.service.run()[0]
        self.assertEqual(row["telegram_message_id"], 701)
        stored = self.store.get_report_delivery(self.event_id)
        self.assertEqual(stored["telegram_message_id"], 701)
        self.assertEqual(stored["coordination_chat_id"], COORDINATION)

    def test_completion_evidence_confirms_delivery_without_changing_status(self):
        report_id, receipt = self.complete_event()
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")
        before = self.service.get(self.event_id)
        self.assertEqual(before.report_id, report_id)
        self.assertFalse(before.report_delivered)
        self.service.run()
        evidence = self.service.get(self.event_id)
        self.assertEqual(evidence.report_id, report_id)
        self.assertTrue(evidence.report_delivered)
        self.assertFalse(evidence.chat_archived)
        merged = ReportCompletion(self.bot_store, self.service).get(self.event_id)
        self.assertEqual(merged.report_id, report_id)
        self.assertTrue(merged.report_delivered)
        self.assertFalse(merged.chat_archived)
        self.assertEqual(self.events.get(self.owner, self.event_id)["status"], "completed")
        self.assertEqual(self.events.get(self.owner, self.event_id)["version"], receipt.version)
        archive = EventService(self.domain, self.identities, ReportCompletion(self.bot_store, self.service))
        with self.assertRaises(Conflict):
            archive.archive(
                self.owner, "archive", self.event_id, expected_version=receipt.version,
            )

    def test_unique_key_prevents_duplicate_job(self):
        self.complete_event()
        self.service.run()
        first = self.store.get_report_delivery(self.event_id)
        second = self.store.ensure_report_delivery(
            event_id=self.event_id,
            outbox_message_id="other-outbox",
            coordination_chat_id=COORDINATION,
        )
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["status"], "succeeded")

    def test_private_updates_and_single_get_updates(self):
        self.complete_event()
        self.service.run()
        assistant = CaptureAssistant()
        recorder = RecordingClient({
            "sendMessage": True, "answerCallbackQuery": True, "editMessageText": True,
        })
        client = TelegramClient("123:synthetic")
        client.call = recorder.call
        joins = JoinRequestHandler(
            self.store,
            ChatAccessService(self.repo, event_member=U1EventMembership(self.domain)),
            GroupBot(self.client),
        )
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
        self.assertNotIn("getUpdates", getsource(ReportDeliveryService))
        self.assertNotIn("getUpdates", getsource(ReportDeliveryService.run))
        seen = []
        chain_ticks(lambda: seen.append(1), self.service.maybe_run, None)()
        self.assertEqual(seen, [1])
        self.assertNotIn("getUpdates", self.sent_methods())
        directory = BoundChatDirectory(
            self.store,
            ChatAccessService(self.repo, event_member=U1EventMembership(self.domain)),
        )
        kinds = {chat.kind for chat in directory.list_chats()}
        self.assertIn(ChatKind.COORDINATION, kinds)

    def test_cli_deliver_reports_does_not_poll(self):
        self.complete_event()
        self.assertEqual(
            main(["--data-dir", str(self.root), "deliver-reports"], client=self.client),
            0,
        )
        self.assertNotIn("getUpdates", self.sent_methods())
        self.assertIn("sendMessage", self.sent_methods())
        self.assertEqual(self.store.get_report_delivery(self.event_id)["status"], "succeeded")

    def test_completed_report_delivery_beyond_100_unrelated(self):
        self.fill_unrelated_outbox(120)
        self.complete_event(body="Отчёт за очередью")
        prefix = self.domain.pending_messages()
        self.assertEqual(len(prefix), 100)
        self.assertFalse(any(
            message["topic"] == "event.completed"
            and message["payload"].get("audience") == "report_delivery"
            for message in prefix
        ))
        rows = self.service.run()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(self.sent_chat_ids(), [COORDINATION])
        self.assertIn("Отчёт за очередью", self.client.calls[0][1]["text"])
        self.assertEqual(self.unacked("event.completed", "report_delivery"), [False])
        self.assertTrue(all(self.unacked("event.advanced")))
        self.assertEqual(len(self.domain.pending_messages()), 100)

    def test_other_audience_completed_is_not_delivered(self):
        self.save_report(self.event_id, "Не для координации")
        with self.domain.transaction(write=True) as db:
            emit(db, "event.completed", self.event_id, {
                "audience": "coordination", "report_id": "ignored",
            })
        self.assertEqual(self.service.run(), [])
        self.assertEqual(self.client.calls, [])
        self.assertIsNone(self.store.get_report_delivery(self.event_id))
        self.assertEqual(self.unacked("event.completed", "coordination"), [True])
        self.assertEqual(self.domain.pending_adapter_messages(), [])

    def test_unknown_topics_are_not_acknowledged(self):
        self.fill_unrelated_outbox(120)
        with self.domain.transaction(write=True) as db:
            emit(db, "task.changed", self.event_id, {"audience": "task_sync", "status": "assigned"})
        self.complete_event()
        self.service.run()
        self.assertEqual(self.store.get_report_delivery(self.event_id)["status"], "succeeded")
        self.assertTrue(all(self.unacked("event.advanced")))
        self.assertEqual(self.unacked("task.changed"), [True])
        self.assertEqual(self.unacked("event.completed", "report_delivery"), [False])
        remaining = self.domain.pending_messages()
        self.assertEqual(len(remaining), 100)
        self.assertTrue(any(message["topic"] == "event.advanced" for message in remaining))

    def parts(self, event_id=None):
        job = self.store.get_report_delivery(event_id or self.event_id)
        if job is None:
            return []
        return self.store.list_report_delivery_parts(job["id"])

    def test_sending_state_is_stored_before_telegram_call(self):
        self.complete_event()
        seen = {}

        def on_call(_method, _params):
            if seen:
                return
            job = self.store.get_report_delivery(self.event_id)
            seen["status"] = job["status"]
            seen["parts"] = [part["status"] for part in self.store.list_report_delivery_parts(job["id"])]

        self.client.on_call = on_call
        row = self.service.run()[0]
        self.assertEqual(seen["status"], "sending")
        self.assertEqual(seen["parts"], ["sending"])
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["telegram_message_id"], 701)

    def test_restart_recovers_sending_as_unknown_without_resend(self):
        self.complete_event()
        message = next(
            item for item in self.domain.pending_adapter_messages()
            if item["topic"] == "event.completed"
        )
        job = self.store.ensure_report_delivery(
            event_id=self.event_id, outbox_message_id=message["message_id"],
            coordination_chat_id=COORDINATION,
        )
        self.store.begin_report_delivery(job["id"], [{"position": 0, "kind": "text", "file_id": None}])
        self.assertEqual(self.store.get_report_delivery(self.event_id)["status"], "sending")
        rows = self.make_service().run()
        self.assertEqual(rows[0]["status"], "unknown")
        self.assertEqual(self.store.get_report_delivery(self.event_id)["status"], "unknown")
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.unacked("event.completed", "report_delivery"), [True])

    def test_crash_after_send_start_becomes_unknown_and_does_not_resend(self):
        self.complete_event()
        self.client.crash_at(0)
        rows = self.service.run()
        self.assertEqual(rows[0]["status"], "unknown")
        self.assertEqual(self.unacked("event.completed", "report_delivery"), [True])
        self.client._crash_at = None
        again = self.make_service().run()
        self.assertEqual(again, [])
        self.assertEqual(self.store.get_report_delivery(self.event_id)["status"], "unknown")
        self.assertEqual(len(self.client.calls), 1)
        self.assertFalse(self.service.get(self.event_id).report_delivered)

    def test_safe_telegram_error_can_retry(self):
        self.complete_event()
        self.client.fail(TelegramError(500))
        failed = self.service.run()[0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.parts()[0]["status"], "failed")
        retried = self.make_service().run()
        self.assertEqual(retried, [])
        self.clock.value = datetime.fromisoformat(failed["next_attempt_at"])
        succeeded = self.make_service().run()[0]
        self.assertEqual(succeeded["status"], "succeeded")
        self.assertEqual(succeeded["telegram_message_id"], 701)

    def test_first_photo_is_not_resent_when_second_fails(self):
        self.complete_event(photos=["AgAC-one", "AgAC-two"])

        def call(method, params=None, *, timeout=15):
            self.client.calls.append((method, params or {}, timeout))
            photo = (params or {}).get("photo")
            two_attempts = sum(
                1 for name, item, *_ in self.client.calls
                if name == "sendPhoto" and item.get("photo") == "AgAC-two"
            )
            if photo == "AgAC-two" and two_attempts == 1:
                raise TelegramError(500)
            self.client._next_id += 1
            return {"message_id": self.client._next_id, "chat": {"id": COORDINATION}}

        self.client.call = call
        failed = self.service.run()[0]
        self.assertEqual(failed["status"], "failed")
        statuses = [part["status"] for part in self.parts()]
        self.assertEqual(statuses, ["succeeded", "failed"])
        self.assertEqual(self.parts()[0]["telegram_message_id"], 701)
        self.clock.value = datetime.fromisoformat(failed["next_attempt_at"])
        retried = self.make_service().run()[0]
        self.assertEqual(retried["status"], "succeeded")
        photos = [params.get("photo") for name, params, *_ in self.client.calls if name == "sendPhoto"]
        self.assertEqual(photos.count("AgAC-one"), 1)
        self.assertEqual(photos, ["AgAC-one", "AgAC-two", "AgAC-two"])
        self.assertEqual([part["status"] for part in self.parts()], ["succeeded", "succeeded"])

    def test_confirmed_photos_are_not_resent_after_restart(self):
        self.complete_event(photos=["AgAC-one", "AgAC-two"])
        first = self.service.run()[0]
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(sum(name == "sendPhoto" for name in self.sent_methods()), 2)
        restarted = self.make_service().run()
        self.assertEqual(restarted, [])
        self.assertEqual(sum(name == "sendPhoto" for name in self.sent_methods()), 2)

    def test_state_survives_sqlite_reopen(self):
        self.complete_event()
        self.service.run()
        reopened = ChatStore(self.store.path)
        stored = reopened.get_report_delivery(self.event_id)
        self.assertEqual(stored["status"], "succeeded")
        self.assertEqual(stored["telegram_message_id"], 701)
        parts = reopened.list_report_delivery_parts(stored["id"])
        self.assertEqual(parts[0]["status"], "succeeded")

    def test_manual_retry_of_unknown_delivery(self):
        self.complete_event()
        self.client.crash_at(0)
        self.service.run()
        self.client.crash_at(None)
        resolved = self.service.resolve(self.event_id, action="retry")
        self.assertEqual(resolved["status"], "failed")
        retried = self.make_service().run()[0]
        self.assertEqual(retried["status"], "succeeded")
        self.assertEqual(retried["telegram_message_id"], 701)
        self.assertEqual(self.unacked("event.completed", "report_delivery"), [False])

    def test_cli_confirm_unknown_delivery_does_not_send(self):
        self.complete_event()
        self.client.crash_at(0)
        self.service.run()
        self.client.crash_at(None)
        self.client.calls.clear()
        self.assertEqual(
            main(
                ["--data-dir", str(self.root), "resolve-report-delivery",
                 "--event-id", self.event_id, "--confirm"],
                client=self.client,
            ),
            0,
        )
        self.assertEqual(self.store.get_report_delivery(self.event_id)["status"], "succeeded")
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.unacked("event.completed", "report_delivery"), [False])

    def test_legacy_report_deliveries_schema_migrates(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            """CREATE TABLE report_deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                outbox_message_id TEXT NOT NULL,
                coordination_chat_id INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL,
                last_attempt_at TEXT,
                delivered_at TEXT,
                telegram_message_id INTEGER,
                last_error TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """INSERT INTO report_deliveries(
                event_id, outbox_message_id, coordination_chat_id, status, attempts,
                next_attempt_at, created_at
            ) VALUES ('legacy-event', 'msg-1', -1001, 'pending', 0, '2030-01-01T00:00:00+00:00',
                      '2030-01-01T00:00:00+00:00')"""
        )
        _migrate_report_deliveries(db)
        db.execute(
            "UPDATE report_deliveries SET status='unknown' WHERE event_id='legacy-event'"
        )
        row = db.execute(
            "SELECT status FROM report_deliveries WHERE event_id='legacy-event'"
        ).fetchone()
        self.assertEqual(row[0], "unknown")
        sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='report_deliveries'"
        ).fetchone()[0]
        self.assertIn("'sending'", sql)
        self.assertIn("'unknown'", sql)

    def test_delivery_interval_is_kept_when_tick_repeats(self):
        self.complete_event()
        service = self.make_service(interval=60)
        service.maybe_run()
        self.assertEqual(len(self.client.calls), 1)
        service.maybe_run()
        self.assertEqual(len(self.client.calls), 1)
