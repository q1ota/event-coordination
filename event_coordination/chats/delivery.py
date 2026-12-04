"""Deliver completed event reports to the coordination group. Does not poll getUpdates."""

import logging
from datetime import datetime, timedelta, timezone
from time import monotonic

from ..bot.telegram import TelegramError, object_value
from ..contracts import CompletionEvidence
from ..errors import NotFound
from ..identity.chat_access import ChatKind
from ..storage import event_row

LOG = logging.getLogger(__name__)

COMPLETED_TOPIC = "event.completed"
CHANGED_TOPIC = "task.changed"


def utc_stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


class ReportDeliveryService:
    """CompletionReader that confirms report_delivered after Telegram accepts the post."""

    def __init__(self, store, reports, domain, client, *, interval=60, clock=None, retry_base_seconds=30):
        self.store = store
        self.reports = reports
        self.domain = domain
        self.client = client
        self.interval = interval if type(interval) is int and interval > 0 else 0
        self.clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))
        self.retry_base_seconds = retry_base_seconds if type(retry_base_seconds) is int and retry_base_seconds > 0 else 30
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
            LOG.exception("Report delivery failed")
            return []
        finally:
            self._next = monotonic() + self.interval

    def get(self, event_id: str) -> CompletionEvidence:
        report = self.reports.read_report(event_id)
        if report is None:
            return CompletionEvidence()
        row = self.store.get_report_delivery(event_id)
        return CompletionEvidence(
            report_id=report["id"],
            report_delivered=row is not None and row["status"] == "succeeded",
            chat_archived=False,
        )

    def run(self) -> list[dict]:
        self._enqueue()
        results = list(self.store.recover_inflight_report_deliveries())
        moment = utc_stamp(self._now())
        for job in self.store.due_report_deliveries(moment):
            try:
                results.append(self._deliver(job))
            except Exception:
                LOG.exception("Report delivery %s failed", job.get("event_id"))
                current = self.store.get_report_delivery(job.get("event_id"))
                if current is not None and current["status"] == "sending":
                    results.append(self._interrupt(current, "unexpected error"))
                else:
                    results.append(self.store.finish_report_delivery(
                        job["id"], status="failed", error="unexpected error",
                        next_attempt_at=self._later(self.retry_base_seconds), attempted=True,
                    ))
        return results

    def _now(self) -> datetime:
        current = self.clock()
        if not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("Delivery clock must be timezone-aware")
        return current.astimezone(timezone.utc)

    def _enqueue(self):
        chat_id = self._coordination_chat_id()
        for message in self.domain.pending_adapter_messages():
            if message.get("topic") == CHANGED_TOPIC:
                continue
            if message.get("topic") != COMPLETED_TOPIC:
                continue
            payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
            if payload.get("audience") != "report_delivery":
                continue
            event_id = message.get("event_id")
            if not isinstance(event_id, str) or not event_id.strip():
                continue
            if chat_id is None:
                continue
            existing = self.store.get_report_delivery(event_id)
            if existing is not None and existing["status"] == "succeeded":
                self._ack(message["message_id"])
                continue
            self.store.ensure_report_delivery(
                event_id=event_id.strip(),
                outbox_message_id=message["message_id"],
                coordination_chat_id=chat_id,
            )

    def _coordination_chat_id(self):
        try:
            binding = self.store.get(ChatKind.COORDINATION, "")
        except NotFound:
            return None
        chat_id = binding.get("telegram_chat_id")
        if type(chat_id) is not int or chat_id >= 0:
            return None
        return chat_id

    def _deliver(self, job) -> dict:
        if job["status"] == "succeeded":
            self._ack(job["outbox_message_id"])
            return job
        if job["status"] in {"unknown", "sending"}:
            return job
        chat_id = job["coordination_chat_id"]
        if type(chat_id) is not int or chat_id >= 0:
            return self.store.finish_report_delivery(
                job["id"], status="failed", error="invalid coordination chat",
                next_attempt_at=self._later(self.retry_base_seconds), attempted=True,
            )
        report = self.reports.read_report(job["event_id"])
        if report is None:
            return self.store.finish_report_delivery(
                job["id"], status="failed", error="report not saved",
                next_attempt_at=self._later(self.retry_base_seconds), attempted=False,
            )
        title = self._event_title(job["event_id"])
        body = self._text(title, report.get("body"))
        planned = self._plan(report, body)
        job = self.store.begin_report_delivery(job["id"], planned)
        first_message_id = job["telegram_message_id"]
        for part in self.store.list_report_delivery_parts(job["id"]):
            if part["status"] == "succeeded":
                if first_message_id is None:
                    first_message_id = part["telegram_message_id"]
                continue
            if part["status"] == "unknown":
                return self._interrupt(job, "send result unknown")
            self.store.mark_report_delivery_part(job["id"], part["position"], status="sending")
            try:
                result = self._send_part(chat_id, part, text=body, title=title)
            except TelegramError as exc:
                self.store.mark_report_delivery_part(
                    job["id"], part["position"], status="failed", error=str(exc.status),
                )
                delay = exc.retry_after if exc.status == 429 and exc.retry_after > 0 else min(
                    3600, self.retry_base_seconds * (2 ** job["attempts"]),
                )
                return self.store.finish_report_delivery(
                    job["id"], status="failed", error=str(exc.status),
                    next_attempt_at=self._later(delay), attempted=True,
                )
            message_id = self._message_id(result)
            self.store.mark_report_delivery_part(
                job["id"], part["position"], status="succeeded", telegram_message_id=message_id,
            )
            if first_message_id is None:
                first_message_id = message_id
        finished = self.store.finish_report_delivery(
            job["id"], status="succeeded", telegram_message_id=first_message_id, attempted=True,
        )
        self._ack(job["outbox_message_id"])
        return finished

    def _plan(self, report, body) -> list[dict]:
        photos = [item.strip() for item in report.get("photos") or [] if isinstance(item, str) and item.strip()]
        if not photos:
            return [{"position": 0, "kind": "text", "file_id": None}]
        parts = [
            {"position": index, "kind": "photo", "file_id": photo}
            for index, photo in enumerate(photos)
        ]
        if len(body) > 1024:
            parts.append({"position": len(parts), "kind": "text", "file_id": None})
        return parts

    def _send_part(self, chat_id, part, *, text, title):
        if part["kind"] == "text":
            return self.client.call("sendMessage", {
                "chat_id": chat_id,
                "text": text,
                "link_preview_options": {"is_disabled": True},
            })
        params = {"chat_id": chat_id, "photo": part["file_id"]}
        if part["position"] == 0:
            params["caption"] = text if len(text) <= 1024 else (title or "Итоги мероприятия")
        return self.client.call("sendPhoto", params)

    def _interrupt(self, job, error) -> dict:
        for part in self.store.list_report_delivery_parts(job["id"]):
            if part["status"] == "sending":
                self.store.mark_report_delivery_part(
                    job["id"], part["position"], status="unknown", error=error,
                )
        return self.store.finish_report_delivery(
            job["id"], status="unknown", error=error, attempted=True,
        )

    def _text(self, title, body) -> str:
        heading = f"Итоги мероприятия «{title}»" if title else "Итоги мероприятия"
        text = body.strip() if isinstance(body, str) and body.strip() else ""
        return f"{heading}\n\n{text}" if text else heading

    def _event_title(self, event_id) -> str:
        try:
            with self.domain.transaction() as db:
                event = event_row(db, event_id)
        except NotFound:
            return ""
        title = event.get("title")
        return title.strip() if isinstance(title, str) and title.strip() else ""

    def _message_id(self, result) -> int | None:
        payload = object_value(result) if not isinstance(result, int) else {}
        message_id = payload.get("message_id")
        if type(message_id) is int and message_id > 0:
            return message_id
        return None

    def resolve(self, event_id: str, *, action: str) -> dict:
        row = self.store.resolve_report_delivery(event_id, action=action)
        if row["status"] == "succeeded":
            self._ack(row["outbox_message_id"])
        return row

    def _ack(self, message_id):
        if not isinstance(message_id, str) or not message_id.strip():
            return
        try:
            self.domain.acknowledge_message(message_id)
        except NotFound:
            return

    def _later(self, seconds: int) -> str:
        return utc_stamp(self._now() + timedelta(seconds=max(1, seconds)))
