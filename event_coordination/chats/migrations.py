"""Numbered chats.sqlite migrations. Applied inside a ChatStore write transaction."""

from pathlib import Path

import sqlite3

from ..errors import Conflict, ValidationError

SCHEMA_VERSION = 2

_REPORT_DELIVERY_TABLE = """CREATE TABLE report_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    outbox_message_id TEXT NOT NULL,
    coordination_chat_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sending', 'succeeded', 'unknown', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    delivered_at TEXT,
    telegram_message_id INTEGER,
    last_error TEXT,
    created_at TEXT NOT NULL
)"""


def execute_sql(db, sql: str) -> None:
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    if statement.strip():
        raise ValidationError("Incomplete SQL schema")


def apply_current_schema(db) -> None:
    sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    execute_sql(db, sql)


def upgrade_report_deliveries(db) -> None:
    """Widen pre-R2 report_deliveries CHECK so sending/unknown can be stored."""
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='report_deliveries'"
    ).fetchone()
    if row is None or not isinstance(row[0], str):
        return
    if "'sending'" in row[0] and "'unknown'" in row[0]:
        return
    db.execute("ALTER TABLE report_deliveries RENAME TO report_deliveries_legacy")
    db.execute(_REPORT_DELIVERY_TABLE)
    db.execute(
        """INSERT INTO report_deliveries(
            id, event_id, outbox_message_id, coordination_chat_id, status, attempts,
            next_attempt_at, last_attempt_at, delivered_at, telegram_message_id, last_error, created_at
        ) SELECT id, event_id, outbox_message_id, coordination_chat_id, status, attempts,
            next_attempt_at, last_attempt_at, delivered_at, telegram_message_id, last_error, created_at
           FROM report_deliveries_legacy"""
    )
    db.execute("DROP TABLE report_deliveries_legacy")
    db.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS report_deliveries_event_chat
           ON report_deliveries(event_id, coordination_chat_id)"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS report_deliveries_due
           ON report_deliveries(status, next_attempt_at)"""
    )


def migrate_v1(db) -> None:
    """Unversioned files (empty, T16–T20, R1–R3) → schema version 1. Does not drop user rows."""
    apply_current_schema(db)
    upgrade_report_deliveries(db)


def _has_column(db, table: str, column: str) -> bool:
    rows = db.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def migrate_v2(db) -> None:
    """Record whether a stored invite was confirmed as a join request. NULL means unknown."""
    if _has_column(db, "invite_links", "creates_join_request"):
        return
    db.execute("ALTER TABLE invite_links ADD COLUMN creates_join_request INTEGER")


MIGRATIONS = {1: migrate_v1, 2: migrate_v2}


def run_migrations(db) -> None:
    current = db.execute("PRAGMA user_version").fetchone()[0]
    if current == SCHEMA_VERSION:
        return
    if type(current) is not int or current < 0 or current > SCHEMA_VERSION:
        raise Conflict(f"Unsupported chats.sqlite schema version: {current}")
    for version in range(current + 1, SCHEMA_VERSION + 1):
        step = MIGRATIONS.get(version)
        if step is None:
            raise Conflict(f"Missing chats.sqlite migration {version}")
        try:
            step(db)
        except Conflict:
            raise
        except Exception as exc:
            raise Conflict(f"chats.sqlite migration {version} failed: {exc}") from exc
        db.execute(f"PRAGMA user_version = {int(version)}")
