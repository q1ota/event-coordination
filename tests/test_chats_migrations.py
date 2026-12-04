import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from event_coordination.chats import migrations
from event_coordination.chats.__main__ import main
from event_coordination.chats.migrations import SCHEMA_VERSION, execute_sql
from event_coordination.chats.store import ChatStore
from event_coordination.errors import Conflict

PRE_R1_SCHEMA = """
CREATE TABLE chats (
    kind TEXT NOT NULL CHECK (kind IN ('coordination', 'territory', 'council', 'event')),
    scope_id TEXT NOT NULL,
    telegram_chat_id INTEGER NOT NULL,
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    bot_id INTEGER NOT NULL,
    bound_at TEXT NOT NULL,
    PRIMARY KEY (kind, scope_id)
);
CREATE UNIQUE INDEX chats_telegram_chat_id ON chats(telegram_chat_id);
CREATE TABLE join_requests (
    update_id INTEGER PRIMARY KEY,
    telegram_chat_id INTEGER NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    decision TEXT NOT NULL CHECK (decision IN ('approve', 'decline')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    error TEXT,
    processed_at TEXT NOT NULL
);
CREATE TABLE access_revocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_chat_id INTEGER NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    error TEXT,
    processed_at TEXT NOT NULL
);
CREATE TABLE membership_reconciliations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_chat_id INTEGER NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    action TEXT NOT NULL CHECK (action IN ('keep', 'revoke', 'protect', 'skip')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    error TEXT,
    processed_at TEXT NOT NULL
);
CREATE TABLE reminder_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('due_soon', 'overdue', 'owner_overdue', 'help')),
    recipient_id TEXT NOT NULL,
    unique_key TEXT NOT NULL,
    due_at TEXT NOT NULL,
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    last_success_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed', 'cancelled')),
    error TEXT,
    payload TEXT,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX reminder_jobs_unique_key ON reminder_jobs(unique_key);
CREATE TABLE report_deliveries (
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
);
CREATE UNIQUE INDEX report_deliveries_event_chat
    ON report_deliveries(event_id, coordination_chat_id);
CREATE TABLE invite_links (
    telegram_chat_id INTEGER NOT NULL,
    invite_link TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    PRIMARY KEY (telegram_chat_id, invite_link)
);
CREATE TABLE chat_archives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    telegram_chat_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'in_progress', 'partially_archived', 'awaiting_operator', 'archived', 'failed'
    )),
    invites_revoked INTEGER NOT NULL DEFAULT 0 CHECK (invites_revoked IN (0, 1)),
    permissions_restricted INTEGER NOT NULL DEFAULT 0 CHECK (permissions_restricted IN (0, 1)),
    pending_requests_processed INTEGER NOT NULL DEFAULT 0 CHECK (pending_requests_processed IN (0, 1)),
    reminders_stopped INTEGER NOT NULL DEFAULT 0 CHECK (reminders_stopped IN (0, 1)),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    archived_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX chat_archives_event_chat ON chat_archives(event_id, telegram_chat_id);
"""

T16_SCHEMA = """
CREATE TABLE chats (
    kind TEXT NOT NULL CHECK (kind IN ('coordination', 'territory', 'council', 'event')),
    scope_id TEXT NOT NULL,
    telegram_chat_id INTEGER NOT NULL,
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    bot_id INTEGER NOT NULL,
    bound_at TEXT NOT NULL,
    PRIMARY KEY (kind, scope_id)
);
CREATE UNIQUE INDEX chats_telegram_chat_id ON chats(telegram_chat_id);
"""


def _write_schema(path: Path, sql: str, *, version=0):
    db = sqlite3.connect(path)
    try:
        execute_sql(db, sql)
        db.execute(f"PRAGMA user_version = {int(version)}")
        db.commit()
    finally:
        db.close()


def _pragma_version(path: Path) -> int:
    db = sqlite3.connect(path)
    try:
        return db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        db.close()


def _tables(path: Path) -> set[str]:
    db = sqlite3.connect(path)
    try:
        rows = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        db.close()


class ChatMigrationTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "chats.sqlite"

    def test_new_database_gets_current_schema_version(self):
        store = ChatStore(self.path)
        self.assertEqual(store.schema_version(), SCHEMA_VERSION)
        self.assertIn("report_delivery_parts", _tables(self.path))
        self.assertIn("chat_archives", _tables(self.path))

    def test_repeat_init_is_idempotent(self):
        ChatStore(self.path)
        ChatStore(self.path)
        self.assertEqual(
            main(["--data-dir", str(self.root), "init"]),
            0,
        )
        self.assertEqual(_pragma_version(self.path), SCHEMA_VERSION)

    def test_current_version_is_left_unchanged(self):
        ChatStore(self.path)
        calls = []

        def should_not_run(db):
            calls.append(1)
            raise AssertionError("current schema must not remigrate")

        with patch.object(migrations, "MIGRATIONS", {1: should_not_run}):
            ChatStore(self.path)
        self.assertEqual(calls, [])
        self.assertEqual(_pragma_version(self.path), SCHEMA_VERSION)

    def test_pre_r1_database_upgrades_without_losing_rows(self):
        _write_schema(self.path, PRE_R1_SCHEMA)
        db = sqlite3.connect(self.path)
        db.execute(
            """INSERT INTO chats(kind, scope_id, telegram_chat_id, title, bot_id, bound_at)
               VALUES ('coordination', '', -1001, 'Координация', 10, '2026-01-01T00:00:00+00:00')"""
        )
        db.execute(
            """INSERT INTO report_deliveries(
                event_id, outbox_message_id, coordination_chat_id, status, attempts,
                next_attempt_at, created_at
            ) VALUES ('evt-1', 'msg-1', -1001, 'pending', 2, '2030-01-01T00:00:00+00:00',
                      '2026-01-01T00:00:00+00:00')"""
        )
        db.execute(
            """INSERT INTO chat_archives(
                event_id, telegram_chat_id, status, next_attempt_at, created_at, updated_at
            ) VALUES ('evt-1', -1002, 'in_progress', '2030-01-01T00:00:00+00:00',
                      '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"""
        )
        db.commit()
        db.close()
        self.assertEqual(_pragma_version(self.path), 0)

        store = ChatStore(self.path)
        self.assertEqual(store.schema_version(), SCHEMA_VERSION)
        binding = store.get("coordination", "")
        self.assertEqual(binding["telegram_chat_id"], -1001)
        delivery = store.get_report_delivery("evt-1")
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["attempts"], 2)
        probe = sqlite3.connect(self.path)
        try:
            sql = probe.execute(
                "SELECT sql FROM sqlite_master WHERE name='report_deliveries'"
            ).fetchone()[0]
        finally:
            probe.close()
        self.assertIn("'sending'", sql)
        self.assertIn("'unknown'", sql)
        self.assertIn("report_delivery_parts", _tables(self.path))
        archive = store.get_chat_archive("evt-1")
        self.assertEqual(archive["status"], "in_progress")
        self.assertTrue(store.archive_blocks_joins(-1002))
        store.finish_report_delivery(delivery["id"], status="unknown")
        self.assertEqual(store.get_report_delivery("evt-1")["status"], "unknown")

    def test_r1_database_matches_pre_r2_chats_schema(self):
        _write_schema(self.path, PRE_R1_SCHEMA)
        db = sqlite3.connect(self.path)
        db.execute(
            """INSERT INTO chats(kind, scope_id, telegram_chat_id, title, bot_id, bound_at)
               VALUES ('event', 'evt-r1', -1099, 'Рабочий', 10, '2026-01-01T00:00:00+00:00')"""
        )
        db.commit()
        db.close()
        store = ChatStore(self.path)
        self.assertEqual(store.get("event", "evt-r1")["title"], "Рабочий")
        self.assertEqual(store.schema_version(), SCHEMA_VERSION)

    def test_r2_unversioned_database_keeps_parts_and_sets_version(self):
        current = Path(__file__).resolve().parents[1] / "event_coordination" / "chats" / "schema.sql"
        _write_schema(self.path, current.read_text(encoding="utf-8"), version=0)
        db = sqlite3.connect(self.path)
        db.execute(
            """INSERT INTO chats(kind, scope_id, telegram_chat_id, title, bot_id, bound_at)
               VALUES ('coordination', '', -1001, 'Координация', 10, '2026-01-01T00:00:00+00:00')"""
        )
        db.execute(
            """INSERT INTO report_deliveries(
                event_id, outbox_message_id, coordination_chat_id, status, attempts,
                next_attempt_at, created_at
            ) VALUES ('evt-r2', 'msg-r2', -1001, 'sending', 1, '2030-01-01T00:00:00+00:00',
                      '2026-01-01T00:00:00+00:00')"""
        )
        delivery_id = db.execute(
            "SELECT id FROM report_deliveries WHERE event_id='evt-r2'"
        ).fetchone()[0]
        db.execute(
            """INSERT INTO report_delivery_parts(
                delivery_id, position, kind, status
            ) VALUES (?, 0, 'text', 'succeeded')""",
            (delivery_id,),
        )
        db.commit()
        db.close()
        store = ChatStore(self.path)
        self.assertEqual(store.schema_version(), SCHEMA_VERSION)
        self.assertEqual(store.get_report_delivery("evt-r2")["status"], "sending")
        parts = store.list_report_delivery_parts(delivery_id)
        self.assertEqual(parts[0]["status"], "succeeded")

    def test_r3_unversioned_database_is_the_same_chats_schema_as_r2(self):
        current = Path(__file__).resolve().parents[1] / "event_coordination" / "chats" / "schema.sql"
        _write_schema(self.path, current.read_text(encoding="utf-8"), version=0)
        ChatStore(self.path)
        self.assertEqual(_pragma_version(self.path), SCHEMA_VERSION)

    def test_t16_only_database_gains_later_tables(self):
        _write_schema(self.path, T16_SCHEMA)
        db = sqlite3.connect(self.path)
        db.execute(
            """INSERT INTO chats(kind, scope_id, telegram_chat_id, title, bot_id, bound_at)
               VALUES ('territory', 'kazan', -1011, 'Казань', 10, '2026-01-01T00:00:00+00:00')"""
        )
        db.commit()
        db.close()
        store = ChatStore(self.path)
        self.assertEqual(store.get("territory", "kazan")["telegram_chat_id"], -1011)
        expected = {
            "chats", "join_requests", "access_revocations", "membership_reconciliations",
            "reminder_jobs", "report_deliveries", "report_delivery_parts", "invite_links",
            "chat_archives",
        }
        self.assertTrue(expected.issubset(_tables(self.path)))

    def test_failed_migration_does_not_raise_user_version(self):
        ChatStore(self.path)

        def boom(db):
            db.execute("CREATE TABLE should_not_remain (id INTEGER PRIMARY KEY)")
            raise RuntimeError("simulated failure")

        steps = dict(migrations.MIGRATIONS)
        steps[SCHEMA_VERSION + 1] = boom
        with patch.object(migrations, "SCHEMA_VERSION", SCHEMA_VERSION + 1), patch.object(
            migrations, "MIGRATIONS", steps
        ):
            with self.assertRaises(Conflict) as caught:
                ChatStore(self.path)
        self.assertIn(f"migration {SCHEMA_VERSION + 1} failed", str(caught.exception))
        self.assertEqual(_pragma_version(self.path), SCHEMA_VERSION)
        self.assertNotIn("should_not_remain", _tables(self.path))

    def test_future_schema_version_is_rejected_without_dropping_data(self):
        ChatStore(self.path)
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA user_version = 99")
        db.commit()
        db.close()
        with self.assertRaises(Conflict) as caught:
            ChatStore(self.path)
        self.assertIn("99", str(caught.exception))
        self.assertEqual(_pragma_version(self.path), 99)
        self.assertIn("chats", _tables(self.path))

    def test_v1_invite_links_keep_url_and_unknown_join_request_flag(self):
        _write_schema(self.path, PRE_R1_SCHEMA, version=1)
        db = sqlite3.connect(self.path)
        db.execute(
            """INSERT INTO chats(kind, scope_id, telegram_chat_id, title, bot_id, bound_at)
               VALUES ('coordination', '', -1001, 'Координация', 10, '2026-01-01T00:00:00+00:00')"""
        )
        db.execute(
            """INSERT INTO invite_links(telegram_chat_id, invite_link, created_at, revoked_at)
               VALUES (-1001, 'https://t.me/+existing', '2026-01-01T00:00:00+00:00', NULL)"""
        )
        db.commit()
        db.close()

        store = ChatStore(self.path)
        self.assertEqual(store.schema_version(), SCHEMA_VERSION)
        probe = sqlite3.connect(self.path)
        try:
            row = probe.execute(
                """SELECT invite_link, revoked_at, creates_join_request
                   FROM invite_links WHERE telegram_chat_id=-1001"""
            ).fetchone()
            columns = [info[1] for info in probe.execute("PRAGMA table_info(invite_links)")]
        finally:
            probe.close()
        self.assertEqual(row[0], "https://t.me/+existing")
        self.assertIsNone(row[1])
        self.assertIsNone(row[2])
        self.assertIn("creates_join_request", columns)
        self.assertEqual(store.get("coordination", "")["title"], "Координация")

        ChatStore(self.path)
        repeat = sqlite3.connect(self.path)
        try:
            migrations.migrate_v2(repeat)
        finally:
            repeat.close()
        again = sqlite3.connect(self.path)
        try:
            flag = again.execute(
                "SELECT creates_join_request FROM invite_links WHERE telegram_chat_id=-1001"
            ).fetchone()[0]
            version = again.execute("PRAGMA user_version").fetchone()[0]
        finally:
            again.close()
        self.assertIsNone(flag)
        self.assertEqual(version, SCHEMA_VERSION)
