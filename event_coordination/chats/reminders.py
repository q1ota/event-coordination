"""Deadline reminders as private Telegram messages. Does not poll getUpdates."""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic

from ..bot.forms import format_datetime
from ..bot.telegram import TelegramError
from ..errors import NotFound
from ..identity.chat_access import U1EventMembership
from ..service import OPEN_TASK_STATES, WORKING_STATES
from ..storage import event_row, task_row
from ..validation import now as utc_now

LOG = logging.getLogger(__name__)

HELP_TOPIC = "task.help_requested"


@dataclass(frozen=True)
class ReminderPolicy:
    due_soon_hours: int = 24
    overdue_after_hours: int = 0
    owner_repeat_hours: int = 12
    retry_base_seconds: int = 30

    @classmethod
    def from_mapping(cls, values) -> "ReminderPolicy":
        data = values if isinstance(values, dict) else {}
        policy = cls(
            due_soon_hours=_hours(data.get("due_soon_hours", 24), "due_soon_hours", minimum=0),
            overdue_after_hours=_hours(data.get("overdue_after_hours", 0), "overdue_after_hours", minimum=0),
            owner_repeat_hours=_hours(data.get("owner_repeat_hours", 12), "owner_repeat_hours", minimum=1),
            retry_base_seconds=_hours(data.get("retry_base_seconds", 30), "retry_base_seconds", minimum=1),
        )
        return policy


def _hours(value, field, *, minimum) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def parse_utc(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def utc_stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def chain_ticks(*ticks):
    active = tuple(item for item in ticks if item is not None)

    def tick():
        for item in active:
            try:
                item()
            except Exception:
                LOG.exception("Background tick step failed")

    return tick


class ReminderScheduler:
    def __init__(
        self, store, domain, directory, profiles, client, *,
        policy=None, interval=60, clock=None, event_member=None,
    ):
        self.store = store
        self.domain = domain
        self.directory = directory
        self.profiles = profiles
        self.client = client
        self.policy = policy if isinstance(policy, ReminderPolicy) else ReminderPolicy.from_mapping(policy)
        self.interval = interval if type(interval) is int and interval > 0 else 0
        self.clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))
        self.event_member = event_member if event_member is not None else U1EventMembership(domain)
        self._next = 0.0

    def maybe_run(self):
        if self.interval <= 0:
            return []
        now = monotonic()
        if now < self._next:
            return []
        try:
            return self.run()
        except Exception:
            LOG.exception("Reminder scheduler failed")
            return []
        finally:
            self._next = monotonic() + self.interval

    def run(self) -> list[dict]:
        self._ensure_deadline_jobs()
        self._ensure_help_jobs()
        results = []
        moment = utc_stamp(self._now())
        for job in self.store.due_reminder_jobs(moment):
            try:
                results.append(self._deliver(job))
            except Exception:
                LOG.exception("Reminder job %s failed", job.get("id"))
                results.append(self.store.finish_reminder_job(
                    job["id"], status="failed", error="unexpected error",
                    next_attempt_at=self._later(self.policy.retry_base_seconds),
                    attempted=True,
                ))
        return results

    def _now(self) -> datetime:
        current = self.clock()
        if isinstance(current, datetime):
            if current.tzinfo is None or current.utcoffset() is None:
                raise ValueError("Reminder clock must be timezone-aware")
            return current.astimezone(timezone.utc)
        parsed = parse_utc(current)
        if parsed is None:
            raise ValueError("Reminder clock must return UTC time")
        return parsed

    def _ensure_deadline_jobs(self):
        current = self._now()
        for task, event in self._open_tasks():
            due = parse_utc(task.get("due_at"))
            if due is None:
                continue
            assignee = task["assignee_id"]
            owner = event["owner_id"]
            soon_at = due - timedelta(hours=self.policy.due_soon_hours)
            overdue_at = due + timedelta(hours=self.policy.overdue_after_hours)
            if self.policy.due_soon_hours > 0 and soon_at <= current < due:
                # Late first run after downtime still sends one due_soon while the deadline is ahead.
                self.store.ensure_reminder_job(
                    task_id=task["id"], kind="due_soon", recipient_id=assignee,
                    unique_key=f"due_soon:{task['id']}:{assignee}",
                    due_at=utc_stamp(soon_at),
                    payload=self._payload(task, event),
                )
            if current >= overdue_at:
                self.store.ensure_reminder_job(
                    task_id=task["id"], kind="overdue", recipient_id=assignee,
                    unique_key=f"overdue:{task['id']}:{assignee}",
                    due_at=utc_stamp(overdue_at),
                    payload=self._payload(task, event),
                )
            interval = timedelta(hours=self.policy.owner_repeat_hours)
            if owner and current >= due + interval:
                elapsed = (current - due).total_seconds()
                slot = int(elapsed // interval.total_seconds())
                fire_at = due + timedelta(seconds=slot * interval.total_seconds())
                self.store.ensure_reminder_job(
                    task_id=task["id"], kind="owner_overdue", recipient_id=owner,
                    unique_key=f"owner_overdue:{task['id']}:{owner}:{utc_stamp(fire_at)}",
                    due_at=utc_stamp(fire_at),
                    payload=self._payload(task, event),
                )

    def _ensure_help_jobs(self):
        for message in self.domain.pending_adapter_messages():
            if message.get("topic") != HELP_TOPIC:
                continue
            payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
            task_id = payload.get("task_id")
            if not isinstance(task_id, str) or not task_id.strip():
                continue
            try:
                task, event = self._read(task_id)
            except NotFound:
                continue
            owner = event.get("owner_id")
            if not isinstance(owner, str) or not owner.strip():
                continue
            data = json.loads(self._payload(task, event))
            data["outbox_message_id"] = message["message_id"]
            data["note"] = payload.get("note") if isinstance(payload.get("note"), str) else ""
            self.store.ensure_reminder_job(
                task_id=task["id"], kind="help", recipient_id=owner,
                unique_key=f"help:{message['message_id']}",
                due_at=message.get("created_at") or utc_now(),
                payload=json.dumps(data, sort_keys=True, ensure_ascii=False),
            )

    def _open_tasks(self):
        with self.domain.transaction() as db:
            rows = db.execute(
                """SELECT t.id, t.event_id FROM tasks t JOIN events e ON e.id=t.event_id
                   WHERE t.status IN ('assigned','in_progress','needs_help')
                     AND e.status IN ('approved','preparing','ongoing')
                   ORDER BY t.due_at, t.id"""
            ).fetchall()
            return [
                (dict(task_row(db, row["id"])), dict(event_row(db, row["event_id"])))
                for row in rows
            ]

    def _read(self, task_id) -> tuple[dict, dict]:
        with self.domain.transaction() as db:
            task = task_row(db, task_id)
            event = event_row(db, task["event_id"])
            return dict(task), dict(event)

    def _deliver(self, job) -> dict:
        try:
            task, event = self._read(job["task_id"])
        except NotFound:
            return self._cancel(job, "task not found")
        if not self._still_relevant(job, task, event):
            self._ack_help(job)
            return self._cancel(job, "no longer relevant")
        recipient = self._recipient(job, task, event)
        if recipient is None or not self._allowed(recipient, event["id"]):
            self._ack_help(job)
            return self._cancel(job, "recipient unavailable")
        telegram_id = self._telegram_id(recipient)
        if telegram_id is None:
            self._ack_help(job)
            return self._cancel(job, "recipient unavailable")
        try:
            self.client.call("sendMessage", {
                "chat_id": telegram_id,
                "text": self._text(job, task, event),
                "link_preview_options": {"is_disabled": True},
            })
        except TelegramError as exc:
            if exc.status in {400, 403}:
                self._ack_help(job)
                return self.store.finish_reminder_job(
                    job["id"], status="cancelled", error=str(exc.status), attempted=True,
                )
            delay = exc.retry_after if exc.status == 429 and exc.retry_after > 0 else min(
                3600, self.policy.retry_base_seconds * (2 ** job["attempts"]),
            )
            return self.store.finish_reminder_job(
                job["id"], status="failed", error=str(exc.status),
                next_attempt_at=self._later(delay), attempted=True,
            )
        self._ack_help(job)
        return self.store.finish_reminder_job(job["id"], status="succeeded", succeeded=True, attempted=True)

    def _still_relevant(self, job, task, event) -> bool:
        if task["status"] not in OPEN_TASK_STATES:
            return False
        if event["status"] not in WORKING_STATES:
            return False
        if job["kind"] in {"due_soon", "overdue"} and task["assignee_id"] != job["recipient_id"]:
            return False
        if job["kind"] == "due_soon":
            due = parse_utc(task.get("due_at"))
            if due is None or self._now() >= due:
                return False
        return True

    def _recipient(self, job, task, event) -> str | None:
        if job["kind"] in {"due_soon", "overdue"}:
            return task["assignee_id"]
        if job["kind"] in {"owner_overdue", "help"}:
            owner = event.get("owner_id")
            return owner if isinstance(owner, str) and owner.strip() else None
        return None

    def _allowed(self, user_id, event_id) -> bool:
        identity = self.directory.get(user_id)
        if identity is None or identity.user_id != user_id or not identity.active:
            return False
        return self.event_member(user_id, event_id) is True

    def _telegram_id(self, user_id) -> int | None:
        try:
            profile = self.profiles.get_profile(user_id)
        except ValueError:
            return None
        sender = profile.telegram_user_id
        if type(sender) is not int or sender <= 0:
            return None
        return sender

    def _text(self, job, task, event) -> str:
        due = format_datetime(task["due_at"])
        title = task["title"]
        if job["kind"] == "due_soon":
            return f"Напоминание: задание «{title}» нужно выполнить до {due}."
        if job["kind"] == "overdue":
            return f"Срок задания «{title}» истёк ({due})."
        if job["kind"] == "owner_overdue":
            return f"Задание «{title}» просрочено. Исполнитель не завершил работу к {due}."
        note = ""
        raw = job.get("payload")
        if isinstance(raw, str) and raw.strip():
            try:
                note = json.loads(raw).get("note") or ""
            except ValueError:
                note = ""
        extra = f" {note}" if note else ""
        return f"Исполнитель запросил помощь по заданию «{title}».{extra}"

    def _payload(self, task, event) -> str:
        return json.dumps(
            {"event_id": event["id"], "title": task["title"]},
            sort_keys=True, ensure_ascii=False,
        )

    def _ack_help(self, job):
        if job["kind"] != "help":
            return
        raw = job.get("payload")
        if not isinstance(raw, str) or not raw.strip():
            return
        try:
            message_id = json.loads(raw).get("outbox_message_id")
        except ValueError:
            return
        if not isinstance(message_id, str) or not message_id.strip():
            return
        try:
            self.domain.acknowledge_message(message_id)
        except NotFound:
            return

    def _cancel(self, job, error) -> dict:
        return self.store.finish_reminder_job(job["id"], status="cancelled", error=error)

    def _later(self, seconds: int) -> str:
        return utc_stamp(self._now() + timedelta(seconds=max(1, seconds)))
