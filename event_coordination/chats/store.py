"""SQLite registry of Telegram groups bound to internal objects."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ..errors import Conflict, NotFound, ValidationError
from ..identity.chat_access import ChatKind
from ..validation import now, text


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
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self.transaction(write=True) as db:
            statement = ""
            for line in schema.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if statement.strip():
                raise ValidationError("Incomplete SQL schema")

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
