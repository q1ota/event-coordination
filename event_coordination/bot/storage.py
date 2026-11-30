"""Persist private conversation screens, coordinator requests and report intake."""
import json
import sqlite3
import time
from contextlib import closing, contextmanager

from ..contracts import CompletionEvidence
from ..errors import Conflict


class BotStore:
    def __init__(self, path, *, retention_days=30):
        self.path = str(path)
        self.retention = retention_days * 86400
        if self.path == ":memory:" or self.retention <= 0:
            raise ValueError("A file and positive draft retention are required")
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dialogs (
                    sender INTEGER PRIMARY KEY, state TEXT NOT NULL,
                    last_update TEXT NOT NULL, updated INTEGER NOT NULL, expires INTEGER
                );
                CREATE INDEX IF NOT EXISTS dialogs_updated ON dialogs(updated);
                CREATE INDEX IF NOT EXISTS dialogs_expiry ON dialogs(expires) WHERE expires IS NOT NULL;
                CREATE TABLE IF NOT EXISTS coordinator_requests (
                    id TEXT PRIMARY KEY, actor_id TEXT NOT NULL, body TEXT NOT NULL,
                    created INTEGER NOT NULL, closed INTEGER
                );
                CREATE TABLE IF NOT EXISTS reports (
                    id TEXT PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
                    author_id TEXT NOT NULL, body TEXT NOT NULL, photos TEXT NOT NULL
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def load(self, db, sender):
        now = int(time.time())
        db.execute("DELETE FROM dialogs WHERE updated <= ?", (now - self.retention,))
        db.execute("DELETE FROM dialogs WHERE expires <= ?", (now,))
        return db.execute("SELECT * FROM dialogs WHERE sender=?", (sender,)).fetchone()

    @staticmethod
    def save(db, sender, state, update_key):
        db.execute("""
            INSERT INTO dialogs VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(sender) DO UPDATE SET state=excluded.state,
                last_update=excluded.last_update, updated=excluded.updated, expires=excluded.expires
        """, (sender, json.dumps(state), update_key, int(time.time()),
              state.get("parent", {}).get("expires")))

    @staticmethod
    def receive_request(db, request_id, actor, body):
        db.execute("INSERT OR IGNORE INTO coordinator_requests VALUES (?, ?, ?, ?, NULL)",
                   (request_id, actor, body, int(time.time())))

    @staticmethod
    def requests(db, offset, limit):
        return db.execute("""
            SELECT id, actor_id, body FROM coordinator_requests WHERE closed IS NULL
            ORDER BY created, id LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()

    @staticmethod
    def request(db, request_id):
        return db.execute("SELECT * FROM coordinator_requests WHERE id=? AND closed IS NULL",
                          (request_id,)).fetchone()

    @staticmethod
    def close_request(db, request_id):
        return db.execute("UPDATE coordinator_requests SET closed=? WHERE id=? AND closed IS NULL",
                          (int(time.time()), request_id)).rowcount

    @staticmethod
    def save_report(db, request_id, event_id, author, body, photos):
        stored = db.execute("SELECT id FROM reports WHERE event_id=?", (event_id,)).fetchone()
        if stored:
            if stored["id"] != request_id:
                raise Conflict("A report already exists")
            return
        db.execute("INSERT INTO reports VALUES (?, ?, ?, ?, ?)",
                   (request_id, event_id, author, body, json.dumps(photos)))

    def read_report(self, event_id):
        """Trusted U4 consumer reads the saved report and Telegram file references."""
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM reports WHERE event_id=?", (event_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["photos"] = json.loads(result["photos"])
            return result

    def get(self, event_id):
        """CompletionReader for U1 until U4 supplies delivery and archive evidence."""
        report = self.read_report(event_id)
        return CompletionEvidence(report_id=report["id"] if report else None)
