import sqlite3

from event_coordination.errors import Conflict, ValidationError
from event_coordination.storage import Store, emit
from tests.support import DomainCase


class StorageTests(DomainCase):
    def test_initialization_is_repeatable_and_foreign_keys_enabled(self):
        Store(self.path)
        with self.store.transaction() as db:
            self.assertEqual(1, db.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(1, db.execute("PRAGMA foreign_keys").fetchone()[0])
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.transaction(write=True) as db:
                db.execute("INSERT INTO participation VALUES ('missing','helper','active',NULL)")

    def test_transaction_rolls_back_and_unknown_schema_is_rejected(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction(write=True) as db:
                db.execute("PRAGMA user_version=99")
                raise RuntimeError("interrupted")
        Store(self.path)
        with self.store.transaction(write=True) as db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(Conflict):
            Store(self.path)

    def test_separate_connections_require_file_database(self):
        with self.assertRaises(ValidationError):
            Store(":memory:")

    def test_adapter_messages_reach_past_unrelated_prefix(self):
        event_id = self.approve().resource_id
        with self.store.transaction(write=True) as db:
            for index in range(120):
                emit(db, "event.advanced", event_id, {"audience": "event_sync", "index": index})
            emit(db, "event.completed", event_id, {
                "audience": "report_delivery", "report_id": "report-1",
            })
            emit(db, "task.help_requested", event_id, {
                "audience": "event_owner", "task_id": "task-1", "note": "Need help",
            })
            emit(db, "event.completed", event_id, {
                "audience": "coordination", "report_id": "report-1",
            })
        prefix = self.store.pending_messages()
        self.assertEqual(len(prefix), 100)
        self.assertFalse(any(
            message["topic"] == "event.completed"
            and message["payload"].get("audience") == "report_delivery"
            for message in prefix
        ))
        self.assertFalse(any(message["topic"] == "task.help_requested" for message in prefix))
        adapter = self.store.pending_adapter_messages()
        self.assertEqual(
            [(message["topic"], message["payload"].get("audience")) for message in adapter],
            [
                ("event.completed", "report_delivery"),
                ("task.help_requested", "event_owner"),
            ],
        )
        after_read = self.store.pending_messages()
        self.assertEqual([message["message_id"] for message in prefix],
                         [message["message_id"] for message in after_read])

    def test_adapter_messages_return_more_than_one_hundred_matches(self):
        event_id = self.approve().resource_id
        with self.store.transaction(write=True) as db:
            for index in range(101):
                emit(db, "task.help_requested", event_id, {
                    "audience": "event_owner", "task_id": f"task-{index}", "note": "Need help",
                })
        adapter = self.store.pending_adapter_messages()
        self.assertEqual(len(adapter), 101)
        self.assertTrue(all(message["topic"] == "task.help_requested" for message in adapter))
        self.assertEqual(len(self.store.pending_messages()), 100)
        self.assertLess(len(self.store.pending_messages()), len(adapter))

    def test_pending_messages_still_exposes_other_topics_for_u1(self):
        event_id = self.approve().resource_id
        with self.store.transaction(write=True) as db:
            emit(db, "event.advanced", event_id, {"audience": "event_sync"})
            emit(db, "event.completed", event_id, {
                "audience": "report_delivery", "report_id": "report-1",
            })
        general = self.store.pending_messages()
        self.assertTrue(any(message["topic"] == "event.advanced" for message in general))
        self.assertTrue(any(
            message["topic"] == "event.completed"
            and message["payload"].get("audience") == "report_delivery"
            for message in general
        ))
        adapter_ids = {message["message_id"] for message in self.store.pending_adapter_messages()}
        advanced = next(message for message in general if message["topic"] == "event.advanced")
        self.assertNotIn(advanced["message_id"], adapter_ids)

    def test_adapter_messages_paginate_more_than_five_hundred_matches(self):
        event_id = self.approve().resource_id
        with self.store.transaction(write=True) as db:
            for index in range(50):
                emit(db, "event.advanced", event_id, {"audience": "event_sync", "index": index})
            for index in range(1200):
                emit(db, "task.help_requested", event_id, {
                    "audience": "event_owner", "task_id": f"task-{index}", "note": "Need help",
                })
            emit(db, "event.completed", event_id, {
                "audience": "coordination", "report_id": "ignored",
            })
        adapter = self.store.pending_adapter_messages()
        self.assertEqual(len(adapter), 1200)
        ids = [message["message_id"] for message in adapter]
        sequences = [message["sequence"] for message in adapter]
        self.assertEqual(len(set(ids)), 1200)
        self.assertEqual(sequences, sorted(sequences))
        self.assertTrue(all(message["topic"] == "task.help_requested" for message in adapter))
        self.assertEqual(sequences[500], adapter[500]["sequence"])
        self.assertGreater(sequences[500], sequences[499])
        unrelated = [
            message for message in self.store.pending_messages(limit=100)
            if message["topic"] == "event.advanced"
        ]
        self.assertTrue(unrelated)
        self.store.acknowledge_message(adapter[0]["message_id"])
        leftover = self.store.pending_adapter_messages()
        self.assertEqual(len(leftover), 1199)
        self.assertNotIn(adapter[0]["message_id"], [message["message_id"] for message in leftover])
        still_advanced = any(
            message["topic"] == "event.advanced"
            for message in self.store.pending_messages(limit=100)
        )
        self.assertTrue(still_advanced)
