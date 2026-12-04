"""SQLite registry of Telegram groups bound to internal objects."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ..errors import Conflict, NotFound, ValidationError
from ..identity.chat_access import ChatKind
from ..validation import now, text
from .migrations import run_migrations, upgrade_report_deliveries as _migrate_report_deliveries


def normalize_scope(kind, scope_id: str) -> tuple[ChatKind, str]:
    try:
        kind = ChatKind(kind)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Unknown chat kind") from exc
    if not isinstance(scope_id, str) or scope_id != scope_id.strip():
        raise ValidationError("scope_id must be a trimmed string")
    if kind == ChatKind.COORDINATION:
        if scope_id:
            raise ValidationError("Coordination chat uses an empty scope_id")
        return kind, ""
    if not scope_id:
        raise ValidationError("scope_id is required")
    return kind, scope_id


class ChatStore:
    def __init__(self, path: str | Path):
        if str(path) == ":memory:":
            raise ValidationError("Use a file database; operations use separate connections")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def transaction(self, *, write: bool = False):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _initialize(self):
        with self.transaction(write=True) as db:
            run_migrations(db)

    def schema_version(self) -> int:
        with self.transaction() as db:
            return db.execute("PRAGMA user_version").fetchone()[0]

    def bind(self, *, kind, scope_id, telegram_chat_id, title, bot_id) -> dict:
        kind, scope_id = normalize_scope(kind, scope_id)
        if type(telegram_chat_id) is not int or telegram_chat_id >= 0:
            raise ValidationError("Telegram group chat_id must be a negative integer")
        if type(bot_id) is not int or bot_id <= 0:
            raise ValidationError("bot_id must be a positive integer")
        title = text(title, "title", 255)
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM chats WHERE kind=? AND scope_id=?",
                (kind.value, scope_id),
            ).fetchone()
            owner = db.execute(
                "SELECT * FROM chats WHERE telegram_chat_id=?",
                (telegram_chat_id,),
            ).fetchone()
            if current is not None:
                if current["telegram_chat_id"] != telegram_chat_id:
                    raise Conflict("This object is already bound to another Telegram chat")
                if owner is not None and (
                    owner["kind"] != kind.value or owner["scope_id"] != scope_id
                ):
                    raise Conflict("This Telegram chat is already bound to another object")
                db.execute(
                    "UPDATE chats SET title=?, bot_id=? WHERE kind=? AND scope_id=?",
                    (title, bot_id, kind.value, scope_id),
                )
                row = db.execute(
                    "SELECT * FROM chats WHERE kind=? AND scope_id=?",
                    (kind.value, scope_id),
                ).fetchone()
                return {**dict(row), "created": False}
            if owner is not None:
                raise Conflict("This Telegram chat is already bound to another object")
            db.execute(
                """INSERT INTO chats(kind, scope_id, telegram_chat_id, title, bot_id, bound_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (kind.value, scope_id, telegram_chat_id, title, bot_id, now()),
            )
            row = db.execute(
                "SELECT * FROM chats WHERE kind=? AND scope_id=?",
                (kind.value, scope_id),
            ).fetchone()
            return {**dict(row), "created": True}

    def get(self, kind, scope_id) -> dict:
        kind, scope_id = normalize_scope(kind, scope_id)
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM chats WHERE kind=? AND scope_id=?",
                (kind.value, scope_id),
            ).fetchone()
            if row is None:
                raise NotFound("Chat binding not found")
            return dict(row)

    def list_bindings(self) -> list[dict]:
        with self.transaction() as db:
            rows = db.execute(
                "SELECT * FROM chats ORDER BY kind, scope_id"
            ).fetchall()
            return [dict(row) for row in rows]

    def get_by_telegram_chat_id(self, telegram_chat_id) -> dict | None:
        if type(telegram_chat_id) is not int:
            return None
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM chats WHERE telegram_chat_id=?",
                (telegram_chat_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_join_request(self, update_id: int) -> dict | None:
        if type(update_id) is not int:
            return None
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM join_requests WHERE update_id=?",
                (update_id,),
            ).fetchone()
            return dict(row) if row else None

    def begin_join_request(
        self, *, update_id: int, telegram_chat_id: int, telegram_user_id: int,
        allowed: bool, decision: str,
    ) -> dict:
        if type(update_id) is not int or update_id < 0:
            raise ValidationError("update_id is required")
        if type(telegram_chat_id) is not int or telegram_chat_id >= 0:
            raise ValidationError("Telegram group chat_id must be a negative integer")
        if type(telegram_user_id) is not int or telegram_user_id <= 0:
            raise ValidationError("telegram_user_id must be a positive integer")
        if decision not in {"approve", "decline"}:
            raise ValidationError("decision must be approve or decline")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM join_requests WHERE update_id=?",
                (update_id,),
            ).fetchone()
            if current is not None and current["status"] == "succeeded":
                return dict(current)
            payload = (
                telegram_chat_id, telegram_user_id, int(bool(allowed)), decision, "pending", None, now(),
            )
            if current is None:
                db.execute(
                    """INSERT INTO join_requests(
                        update_id, telegram_chat_id, telegram_user_id, allowed, decision, status, error, processed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (update_id, *payload),
                )
            else:
                db.execute(
                    """UPDATE join_requests SET telegram_chat_id=?, telegram_user_id=?, allowed=?,
                       decision=?, status=?, error=?, processed_at=? WHERE update_id=? AND status!='succeeded'""",
                    (*payload, update_id),
                )
            row = db.execute(
                "SELECT * FROM join_requests WHERE update_id=?",
                (update_id,),
            ).fetchone()
            return dict(row)

    def finish_join_request(self, update_id: int, *, status: str, error: str | None = None) -> dict:
        if status not in {"succeeded", "failed"}:
            raise ValidationError("status must be succeeded or failed")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM join_requests WHERE update_id=?",
                (update_id,),
            ).fetchone()
            if current is None:
                raise NotFound("Join request not found")
            if current["status"] == "succeeded":
                return dict(current)
            db.execute(
                "UPDATE join_requests SET status=?, error=?, processed_at=? WHERE update_id=?",
                (status, error, now(), update_id),
            )
            row = db.execute(
                "SELECT * FROM join_requests WHERE update_id=?",
                (update_id,),
            ).fetchone()
            return dict(row)

    def latest_revocation(self, telegram_chat_id, telegram_user_id) -> dict | None:
        if type(telegram_chat_id) is not int or type(telegram_user_id) is not int:
            return None
        with self.transaction() as db:
            row = db.execute(
                """SELECT * FROM access_revocations
                   WHERE telegram_chat_id=? AND telegram_user_id=?
                   ORDER BY id DESC LIMIT 1""",
                (telegram_chat_id, telegram_user_id),
            ).fetchone()
            return dict(row) if row else None

    def begin_revocation(self, *, telegram_chat_id: int, telegram_user_id: int, reason: str) -> dict:
        if type(telegram_chat_id) is not int or telegram_chat_id >= 0:
            raise ValidationError("Telegram group chat_id must be a negative integer")
        if type(telegram_user_id) is not int or telegram_user_id <= 0:
            raise ValidationError("telegram_user_id must be a positive integer")
        reason = text(reason, "reason", 4000)
        with self.transaction(write=True) as db:
            db.execute(
                """INSERT INTO access_revocations(
                    telegram_chat_id, telegram_user_id, reason, status, error, processed_at
                ) VALUES (?, ?, ?, 'pending', NULL, ?)""",
                (telegram_chat_id, telegram_user_id, reason, now()),
            )
            row = db.execute("SELECT * FROM access_revocations WHERE id=last_insert_rowid()").fetchone()
            return dict(row)

    def finish_revocation(self, revocation_id: int, *, status: str, error: str | None = None) -> dict:
        if status not in {"succeeded", "failed"}:
            raise ValidationError("status must be succeeded or failed")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM access_revocations WHERE id=?",
                (revocation_id,),
            ).fetchone()
            if current is None:
                raise NotFound("Revocation not found")
            if current["status"] == "succeeded":
                return dict(current)
            db.execute(
                "UPDATE access_revocations SET status=?, error=?, processed_at=? WHERE id=?",
                (status, error, now(), revocation_id),
            )
            row = db.execute(
                "SELECT * FROM access_revocations WHERE id=?",
                (revocation_id,),
            ).fetchone()
            return dict(row)

    def list_known_members(self, telegram_chat_id) -> list[int]:
        """Telegram IDs already seen by U4 for this chat. Not a Telegram roster."""
        if type(telegram_chat_id) is not int:
            return []
        with self.transaction() as db:
            rows = db.execute(
                """
                SELECT telegram_user_id FROM join_requests
                 WHERE telegram_chat_id=? AND decision='approve' AND status='succeeded'
                UNION
                SELECT telegram_user_id FROM access_revocations
                 WHERE telegram_chat_id=?
                UNION
                SELECT telegram_user_id FROM membership_reconciliations
                 WHERE telegram_chat_id=? AND action IN ('keep', 'revoke', 'protect')
                """,
                (telegram_chat_id, telegram_chat_id, telegram_chat_id),
            ).fetchall()
        members = []
        for row in rows:
            sender = row["telegram_user_id"]
            if type(sender) is int and sender > 0:
                members.append(sender)
        return sorted(members)

    def latest_reconciliation(self, telegram_chat_id, telegram_user_id) -> dict | None:
        if type(telegram_chat_id) is not int or type(telegram_user_id) is not int:
            return None
        with self.transaction() as db:
            row = db.execute(
                """SELECT * FROM membership_reconciliations
                   WHERE telegram_chat_id=? AND telegram_user_id=?
                   ORDER BY id DESC LIMIT 1""",
                (telegram_chat_id, telegram_user_id),
            ).fetchone()
            return dict(row) if row else None

    def begin_reconciliation(
        self, *, telegram_chat_id: int, telegram_user_id: int, allowed: bool, action: str,
    ) -> dict:
        if type(telegram_chat_id) is not int or telegram_chat_id >= 0:
            raise ValidationError("Telegram group chat_id must be a negative integer")
        if type(telegram_user_id) is not int or telegram_user_id <= 0:
            raise ValidationError("telegram_user_id must be a positive integer")
        if action not in {"keep", "revoke", "protect", "skip"}:
            raise ValidationError("action must be keep, revoke, protect or skip")
        with self.transaction(write=True) as db:
            db.execute(
                """INSERT INTO membership_reconciliations(
                    telegram_chat_id, telegram_user_id, allowed, action, status, error, processed_at
                ) VALUES (?, ?, ?, ?, 'pending', NULL, ?)""",
                (telegram_chat_id, telegram_user_id, int(bool(allowed)), action, now()),
            )
            row = db.execute(
                "SELECT * FROM membership_reconciliations WHERE id=last_insert_rowid()"
            ).fetchone()
            return dict(row)

    def finish_reconciliation(self, reconciliation_id: int, *, status: str, error: str | None = None) -> dict:
        if status not in {"succeeded", "failed"}:
            raise ValidationError("status must be succeeded or failed")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM membership_reconciliations WHERE id=?",
                (reconciliation_id,),
            ).fetchone()
            if current is None:
                raise NotFound("Reconciliation not found")
            if current["status"] == "succeeded":
                return dict(current)
            db.execute(
                "UPDATE membership_reconciliations SET status=?, error=?, processed_at=? WHERE id=?",
                (status, error, now(), reconciliation_id),
            )
            row = db.execute(
                "SELECT * FROM membership_reconciliations WHERE id=?",
                (reconciliation_id,),
            ).fetchone()
            return dict(row)

    def ensure_reminder_job(
        self, *, task_id: str, kind: str, recipient_id: str, unique_key: str,
        due_at: str, payload: str | None = None,
    ) -> dict:
        task_id = text(task_id, "task_id", 80)
        recipient_id = text(recipient_id, "recipient_id", 80)
        unique_key = text(unique_key, "unique_key", 200)
        due_at = text(due_at, "due_at", 80)
        if kind not in {"due_soon", "overdue", "owner_overdue", "help"}:
            raise ValidationError("Unknown reminder kind")
        created = now()
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM reminder_jobs WHERE unique_key=?",
                (unique_key,),
            ).fetchone()
            if current is not None:
                return dict(current)
            db.execute(
                """INSERT INTO reminder_jobs(
                    task_id, kind, recipient_id, unique_key, due_at, next_attempt_at,
                    last_attempt_at, last_success_at, attempts, status, error, payload, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, 0, 'pending', NULL, ?, ?)""",
                (task_id, kind, recipient_id, unique_key, due_at, due_at, payload, created),
            )
            row = db.execute(
                "SELECT * FROM reminder_jobs WHERE id=last_insert_rowid()"
            ).fetchone()
            return dict(row)

    def due_reminder_jobs(self, when: str) -> list[dict]:
        when = text(when, "when", 80)
        with self.transaction() as db:
            rows = db.execute(
                """SELECT * FROM reminder_jobs
                   WHERE status IN ('pending', 'failed') AND next_attempt_at<=?
                   ORDER BY next_attempt_at, id""",
                (when,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_reminder_job(self, unique_key: str) -> dict | None:
        if not isinstance(unique_key, str) or not unique_key.strip():
            return None
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM reminder_jobs WHERE unique_key=?",
                (unique_key.strip(),),
            ).fetchone()
            return dict(row) if row else None

    def finish_reminder_job(
        self, job_id: int, *, status: str, error: str | None = None,
        next_attempt_at: str | None = None, attempted: bool = False, succeeded: bool = False,
    ) -> dict:
        if status not in {"pending", "succeeded", "failed", "cancelled"}:
            raise ValidationError("Unknown reminder status")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM reminder_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if current is None:
                raise NotFound("Reminder job not found")
            if current["status"] == "succeeded":
                return dict(current)
            attempts = current["attempts"] + 1 if attempted else current["attempts"]
            last_attempt = now() if attempted else current["last_attempt_at"]
            last_success = now() if succeeded else current["last_success_at"]
            nxt = next_attempt_at if next_attempt_at is not None else current["next_attempt_at"]
            db.execute(
                """UPDATE reminder_jobs SET status=?, error=?, next_attempt_at=?,
                   last_attempt_at=?, last_success_at=?, attempts=? WHERE id=? AND status!='succeeded'""",
                (status, error, nxt, last_attempt, last_success, attempts, job_id),
            )
            row = db.execute("SELECT * FROM reminder_jobs WHERE id=?", (job_id,)).fetchone()
            return dict(row)

    def ensure_report_delivery(
        self, *, event_id: str, outbox_message_id: str, coordination_chat_id: int,
    ) -> dict:
        event_id = text(event_id, "event_id", 80)
        outbox_message_id = text(outbox_message_id, "outbox_message_id", 80)
        if type(coordination_chat_id) is not int or coordination_chat_id >= 0:
            raise ValidationError("Telegram group chat_id must be a negative integer")
        created = now()
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM report_deliveries WHERE event_id=? AND coordination_chat_id=?",
                (event_id, coordination_chat_id),
            ).fetchone()
            if current is not None:
                return dict(current)
            db.execute(
                """INSERT INTO report_deliveries(
                    event_id, outbox_message_id, coordination_chat_id, status, attempts,
                    next_attempt_at, last_attempt_at, delivered_at, telegram_message_id,
                    last_error, created_at
                ) VALUES (?, ?, ?, 'pending', 0, ?, NULL, NULL, NULL, NULL, ?)""",
                (event_id, outbox_message_id, coordination_chat_id, created, created),
            )
            row = db.execute(
                "SELECT * FROM report_deliveries WHERE id=last_insert_rowid()"
            ).fetchone()
            return dict(row)

    def get_report_delivery(self, event_id) -> dict | None:
        if not isinstance(event_id, str) or not event_id.strip():
            return None
        with self.transaction() as db:
            row = db.execute(
                """SELECT * FROM report_deliveries WHERE event_id=?
                   ORDER BY id DESC LIMIT 1""",
                (event_id.strip(),),
            ).fetchone()
            return dict(row) if row else None

    def due_report_deliveries(self, when: str) -> list[dict]:
        when = text(when, "when", 80)
        with self.transaction() as db:
            rows = db.execute(
                """SELECT * FROM report_deliveries
                   WHERE status IN ('pending', 'failed') AND next_attempt_at<=?
                   ORDER BY next_attempt_at, id""",
                (when,),
            ).fetchall()
            return [dict(row) for row in rows]

    def recover_inflight_report_deliveries(self) -> list[dict]:
        """Mark leftover in-flight sends as unknown. Does not retry them."""
        recovered = []
        with self.transaction(write=True) as db:
            rows = db.execute(
                "SELECT * FROM report_deliveries WHERE status='sending' ORDER BY id"
            ).fetchall()
            for row in rows:
                db.execute(
                    """UPDATE report_delivery_parts SET status='unknown',
                       last_error=COALESCE(last_error, 'send interrupted')
                       WHERE delivery_id=? AND status='sending'""",
                    (row["id"],),
                )
                db.execute(
                    """UPDATE report_deliveries SET status='unknown',
                       last_error='send interrupted before telegram result was stored'
                       WHERE id=? AND status='sending'""",
                    (row["id"],),
                )
                updated = db.execute(
                    "SELECT * FROM report_deliveries WHERE id=?", (row["id"],)
                ).fetchone()
                recovered.append(dict(updated))
        return recovered

    def begin_report_delivery(self, delivery_id: int, parts: list[dict]) -> dict:
        if type(delivery_id) is not int or delivery_id <= 0:
            raise ValidationError("delivery_id is required")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM report_deliveries WHERE id=?", (delivery_id,),
            ).fetchone()
            if current is None:
                raise NotFound("Report delivery not found")
            if current["status"] == "succeeded":
                return dict(current)
            for item in parts:
                position = item.get("position")
                kind = item.get("kind")
                if type(position) is not int or position < 0:
                    raise ValidationError("part position is required")
                if kind not in {"text", "photo"}:
                    raise ValidationError("Unknown report delivery part kind")
                file_id = item.get("file_id")
                file_id = file_id.strip() if isinstance(file_id, str) and file_id.strip() else None
                existing = db.execute(
                    "SELECT id FROM report_delivery_parts WHERE delivery_id=? AND position=?",
                    (delivery_id, position),
                ).fetchone()
                if existing is None:
                    db.execute(
                        """INSERT INTO report_delivery_parts(
                            delivery_id, position, kind, file_id, telegram_message_id, status, last_error
                        ) VALUES (?, ?, ?, ?, NULL, 'pending', NULL)""",
                        (delivery_id, position, kind, file_id),
                    )
            db.execute(
                "UPDATE report_deliveries SET status='sending' WHERE id=? AND status!='succeeded'",
                (delivery_id,),
            )
            first = db.execute(
                """SELECT position FROM report_delivery_parts
                   WHERE delivery_id=? AND status IN ('pending', 'failed')
                   ORDER BY position LIMIT 1""",
                (delivery_id,),
            ).fetchone()
            if first is not None:
                db.execute(
                    "UPDATE report_delivery_parts SET status='sending' WHERE delivery_id=? AND position=?",
                    (delivery_id, first["position"]),
                )
            row = db.execute(
                "SELECT * FROM report_deliveries WHERE id=?", (delivery_id,),
            ).fetchone()
            return dict(row)

    def list_report_delivery_parts(self, delivery_id) -> list[dict]:
        if type(delivery_id) is not int:
            return []
        with self.transaction() as db:
            rows = db.execute(
                """SELECT * FROM report_delivery_parts
                   WHERE delivery_id=? ORDER BY position""",
                (delivery_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_report_delivery_part(
        self, delivery_id: int, position: int, *, status: str,
        telegram_message_id=None, error: str | None = None,
    ) -> dict:
        if status not in {"pending", "sending", "succeeded", "unknown", "failed"}:
            raise ValidationError("Unknown report delivery part status")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM report_delivery_parts WHERE delivery_id=? AND position=?",
                (delivery_id, position),
            ).fetchone()
            if current is None:
                raise NotFound("Report delivery part not found")
            if current["status"] == "succeeded":
                return dict(current)
            message_id = current["telegram_message_id"]
            if status == "succeeded" and type(telegram_message_id) is int and telegram_message_id > 0:
                message_id = telegram_message_id
            db.execute(
                """UPDATE report_delivery_parts SET status=?, telegram_message_id=?, last_error=?
                   WHERE delivery_id=? AND position=? AND status!='succeeded'""",
                (status, message_id, error, delivery_id, position),
            )
            row = db.execute(
                "SELECT * FROM report_delivery_parts WHERE delivery_id=? AND position=?",
                (delivery_id, position),
            ).fetchone()
            return dict(row)

    def resolve_report_delivery(self, event_id: str, *, action: str) -> dict:
        action = text(action, "action", 20)
        if action not in {"retry", "confirm"}:
            raise ValidationError("Unknown report delivery resolution")
        row = self.get_report_delivery(event_id)
        if row is None:
            raise NotFound("Report delivery not found")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM report_deliveries WHERE id=?", (row["id"],),
            ).fetchone()
            if current is None:
                raise NotFound("Report delivery not found")
            if current["status"] == "succeeded":
                return dict(current)
            if current["status"] not in {"unknown", "sending"}:
                raise ValidationError("Only unknown deliveries can be resolved manually")
            if action == "retry":
                db.execute(
                    """UPDATE report_delivery_parts SET status='failed',
                       last_error=COALESCE(last_error, 'operator retry')
                       WHERE delivery_id=? AND status IN ('sending', 'unknown')""",
                    (current["id"],),
                )
                db.execute(
                    """UPDATE report_deliveries SET status='failed', last_error='operator retry',
                       next_attempt_at=? WHERE id=? AND status!='succeeded'""",
                    (now(), current["id"]),
                )
            else:
                db.execute(
                    """UPDATE report_delivery_parts SET status='succeeded',
                       last_error=COALESCE(last_error, 'operator-confirmed')
                       WHERE delivery_id=? AND status!='succeeded'""",
                    (current["id"],),
                )
                db.execute(
                    """UPDATE report_deliveries SET status='succeeded',
                       last_error='operator-confirmed', delivered_at=?
                       WHERE id=? AND status!='succeeded'""",
                    (now(), current["id"]),
                )
            updated = db.execute(
                "SELECT * FROM report_deliveries WHERE id=?", (current["id"],),
            ).fetchone()
            return dict(updated)

    def finish_report_delivery(
        self, delivery_id: int, *, status: str, error: str | None = None,
        next_attempt_at: str | None = None, telegram_message_id=None, attempted: bool = False,
    ) -> dict:
        if status not in {"pending", "sending", "succeeded", "unknown", "failed"}:
            raise ValidationError("Unknown report delivery status")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM report_deliveries WHERE id=?",
                (delivery_id,),
            ).fetchone()
            if current is None:
                raise NotFound("Report delivery not found")
            if current["status"] == "succeeded":
                return dict(current)
            attempts = current["attempts"] + 1 if attempted else current["attempts"]
            last_attempt = now() if attempted else current["last_attempt_at"]
            delivered_at = now() if status == "succeeded" else current["delivered_at"]
            message_id = current["telegram_message_id"]
            if status == "succeeded" and type(telegram_message_id) is int and telegram_message_id > 0:
                message_id = telegram_message_id
            nxt = next_attempt_at if next_attempt_at is not None else current["next_attempt_at"]
            db.execute(
                """UPDATE report_deliveries SET status=?, last_error=?, next_attempt_at=?,
                   last_attempt_at=?, delivered_at=?, telegram_message_id=?, attempts=?
                   WHERE id=? AND status!='succeeded'""",
                (status, error, nxt, last_attempt, delivered_at, message_id, attempts, delivery_id),
            )
            row = db.execute("SELECT * FROM report_deliveries WHERE id=?", (delivery_id,)).fetchone()
            return dict(row)

    def succeeded_report_deliveries(self) -> list[dict]:
        with self.transaction() as db:
            rows = db.execute(
                """SELECT * FROM report_deliveries WHERE status='succeeded'
                   ORDER BY id"""
            ).fetchall()
            return [dict(row) for row in rows]

    def record_invite_link(self, telegram_chat_id, invite_link, *, creates_join_request=None) -> None:
        if type(telegram_chat_id) is not int or telegram_chat_id >= 0:
            raise ValidationError("Telegram group chat_id must be a negative integer")
        if not isinstance(invite_link, str) or not invite_link.startswith("https://t.me/+"):
            raise ValidationError("invite_link is required")
        if creates_join_request not in {None, True}:
            raise ValidationError("invite link must require a join request")
        confirmed = 1 if creates_join_request is True else None
        with self.transaction(write=True) as db:
            db.execute(
                """INSERT OR IGNORE INTO invite_links(
                       telegram_chat_id, invite_link, created_at, revoked_at, creates_join_request
                   ) VALUES (?, ?, ?, NULL, ?)""",
                (telegram_chat_id, invite_link.strip(), now(), confirmed),
            )

    def list_active_invite_links(self, telegram_chat_id) -> list[str]:
        if type(telegram_chat_id) is not int:
            return []
        with self.transaction() as db:
            rows = db.execute(
                """SELECT invite_link FROM invite_links
                   WHERE telegram_chat_id=? AND revoked_at IS NULL""",
                (telegram_chat_id,),
            ).fetchall()
            return [row["invite_link"] for row in rows]

    def mark_invite_revoked(self, telegram_chat_id, invite_link) -> None:
        if type(telegram_chat_id) is not int or not isinstance(invite_link, str):
            return
        with self.transaction(write=True) as db:
            db.execute(
                """UPDATE invite_links SET revoked_at=COALESCE(revoked_at, ?)
                   WHERE telegram_chat_id=? AND invite_link=?""",
                (now(), telegram_chat_id, invite_link.strip()),
            )

    def list_open_join_requests(self, telegram_chat_id) -> list[dict]:
        if type(telegram_chat_id) is not int:
            return []
        with self.transaction() as db:
            rows = db.execute(
                """SELECT * FROM join_requests
                   WHERE telegram_chat_id=? AND status IN ('pending', 'failed')
                   ORDER BY update_id""",
                (telegram_chat_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def ensure_chat_archive(self, *, event_id: str, telegram_chat_id: int) -> dict:
        event_id = text(event_id, "event_id", 80)
        if type(telegram_chat_id) is not int or telegram_chat_id >= 0:
            raise ValidationError("Telegram group chat_id must be a negative integer")
        created = now()
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM chat_archives WHERE event_id=? AND telegram_chat_id=?",
                (event_id, telegram_chat_id),
            ).fetchone()
            if current is not None:
                return dict(current)
            db.execute(
                """INSERT INTO chat_archives(
                    event_id, telegram_chat_id, status, invites_revoked, permissions_restricted,
                    pending_requests_processed, reminders_stopped, attempts, next_attempt_at,
                    last_attempt_at, archived_at, last_error, created_at, updated_at
                ) VALUES (?, ?, 'pending', 0, 0, 0, 0, 0, ?, NULL, NULL, NULL, ?, ?)""",
                (event_id, telegram_chat_id, created, created, created),
            )
            row = db.execute(
                "SELECT * FROM chat_archives WHERE id=last_insert_rowid()"
            ).fetchone()
            return dict(row)

    def get_chat_archive(self, event_id) -> dict | None:
        if not isinstance(event_id, str) or not event_id.strip():
            return None
        with self.transaction() as db:
            row = db.execute(
                """SELECT * FROM chat_archives WHERE event_id=?
                   ORDER BY id DESC LIMIT 1""",
                (event_id.strip(),),
            ).fetchone()
            return dict(row) if row else None

    def get_chat_archive_by_chat(self, telegram_chat_id) -> dict | None:
        if type(telegram_chat_id) is not int:
            return None
        with self.transaction() as db:
            row = db.execute(
                """SELECT * FROM chat_archives WHERE telegram_chat_id=?
                   ORDER BY id DESC LIMIT 1""",
                (telegram_chat_id,),
            ).fetchone()
            return dict(row) if row else None

    def archive_blocks_joins(self, telegram_chat_id) -> bool:
        row = self.get_chat_archive_by_chat(telegram_chat_id)
        if row is None:
            return False
        return row["status"] in {
            "pending", "in_progress", "partially_archived", "awaiting_operator", "archived",
        }

    def due_chat_archives(self, when: str) -> list[dict]:
        when = text(when, "when", 80)
        with self.transaction() as db:
            rows = db.execute(
                """SELECT * FROM chat_archives
                   WHERE status IN ('pending', 'in_progress', 'partially_archived',
                                    'awaiting_operator', 'failed')
                     AND next_attempt_at<=?
                   ORDER BY next_attempt_at, id""",
                (when,),
            ).fetchall()
            return [dict(row) for row in rows]

    def finish_chat_archive(
        self, archive_id: int, *, status: str, error: str | None = None,
        next_attempt_at: str | None = None, attempted: bool = False,
        invites_revoked=None, permissions_restricted=None,
        pending_requests_processed=None, reminders_stopped=None,
    ) -> dict:
        allowed = {
            "pending", "in_progress", "partially_archived", "awaiting_operator", "archived", "failed",
        }
        if status not in allowed:
            raise ValidationError("Unknown chat archive status")
        with self.transaction(write=True) as db:
            current = db.execute(
                "SELECT * FROM chat_archives WHERE id=?",
                (archive_id,),
            ).fetchone()
            if current is None:
                raise NotFound("Chat archive not found")
            if current["status"] == "archived":
                return dict(current)
            attempts = current["attempts"] + 1 if attempted else current["attempts"]
            last_attempt = now() if attempted else current["last_attempt_at"]
            archived_at = now() if status == "archived" else current["archived_at"]
            nxt = next_attempt_at if next_attempt_at is not None else current["next_attempt_at"]
            flags = {
                "invites_revoked": current["invites_revoked"],
                "permissions_restricted": current["permissions_restricted"],
                "pending_requests_processed": current["pending_requests_processed"],
                "reminders_stopped": current["reminders_stopped"],
            }
            if invites_revoked is not None:
                flags["invites_revoked"] = int(bool(invites_revoked) or flags["invites_revoked"])
            if permissions_restricted is not None:
                flags["permissions_restricted"] = int(
                    bool(permissions_restricted) or flags["permissions_restricted"]
                )
            if pending_requests_processed is not None:
                flags["pending_requests_processed"] = int(
                    bool(pending_requests_processed) or flags["pending_requests_processed"]
                )
            if reminders_stopped is not None:
                flags["reminders_stopped"] = int(bool(reminders_stopped) or flags["reminders_stopped"])
            db.execute(
                """UPDATE chat_archives SET status=?, last_error=?, next_attempt_at=?,
                   last_attempt_at=?, archived_at=?, attempts=?, invites_revoked=?,
                   permissions_restricted=?, pending_requests_processed=?, reminders_stopped=?,
                   updated_at=?
                   WHERE id=? AND status!='archived'""",
                (
                    status, error, nxt, last_attempt, archived_at, attempts,
                    flags["invites_revoked"], flags["permissions_restricted"],
                    flags["pending_requests_processed"], flags["reminders_stopped"],
                    now(), archive_id,
                ),
            )
            row = db.execute("SELECT * FROM chat_archives WHERE id=?", (archive_id,)).fetchone()
            return dict(row)

    def cancel_reminder_jobs_for_event(self, event_id: str, *, error: str) -> int:
        event_id = text(event_id, "event_id", 80)
        error = text(error, "error", 4000)
        cancelled = 0
        with self.transaction(write=True) as db:
            rows = db.execute(
                """SELECT id, payload FROM reminder_jobs
                   WHERE status IN ('pending', 'failed')"""
            ).fetchall()
            for row in rows:
                payload = row["payload"]
                matched = False
                if isinstance(payload, str) and payload.strip():
                    try:
                        data = json.loads(payload)
                    except ValueError:
                        data = None
                    if isinstance(data, dict) and data.get("event_id") == event_id:
                        matched = True
                if not matched:
                    continue
                db.execute(
                    """UPDATE reminder_jobs SET status='cancelled', error=?
                       WHERE id=? AND status IN ('pending', 'failed')""",
                    (error, row["id"]),
                )
                cancelled += 1
        return cancelled
