"""Archive an event working group after the report is delivered. Does not poll getUpdates."""

import logging
from datetime import datetime, timedelta, timezone
from time import monotonic

from ..bot.telegram import TelegramError, object_value
from ..contracts import CompletionEvidence
from ..errors import NotFound
from ..identity.chat_access import ChatKind
from .directory import _can_restrict

LOG = logging.getLogger(__name__)

CLOSED_PERMISSIONS = {
    "can_send_messages": False,
    "can_send_audios": False,
    "can_send_documents": False,
    "can_send_photos": False,
    "can_send_videos": False,
    "can_send_video_notes": False,
    "can_send_voice_notes": False,
    "can_send_polls": False,
    "can_send_other_messages": False,
    "can_add_web_page_previews": False,
    "can_change_info": False,
    "can_invite_users": False,
    "can_pin_messages": False,
    "can_manage_topics": False,
}

OPERATOR_STATUSES = {403}
RETRY_STATUSES = {0, 429} | set(range(500, 600))
# Documented Telegram API identifiers only. Unknown 400 is not treated as success.
_INVITE_GONE_TOKENS = ("INVITE_HASH_EXPIRED", "INVITE_HASH_INVALID")
_JOIN_REQUEST_GONE_TOKENS = ("HIDE_REQUESTER_MISSING", "USER_ALREADY_PARTICIPANT")


def utc_stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


class ArchiveService:
    """CompletionReader that sets chat_archived after Telegram confirms the working-chat lock."""

    def __init__(self, store, reports, domain, bot, *, interval=60, clock=None, retry_base_seconds=30):
        self.store = store
        self.reports = reports
        self.domain = domain
        self.bot = bot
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
            LOG.exception("Chat archive failed")
            return []
        finally:
            self._next = monotonic() + self.interval

    def get(self, event_id: str) -> CompletionEvidence:
        report = self.reports.read_report(event_id)
        if report is None:
            return CompletionEvidence()
        delivery = self.store.get_report_delivery(event_id)
        archive = self.store.get_chat_archive(event_id)
        return CompletionEvidence(
            report_id=report["id"],
            report_delivered=delivery is not None and delivery["status"] == "succeeded",
            chat_archived=archive is not None and archive["status"] == "archived",
        )

    def run(self) -> list[dict]:
        self._enqueue()
        results = []
        moment = utc_stamp(self._now())
        for job in self.store.due_chat_archives(moment):
            try:
                results.append(self._archive(job))
            except Exception:
                LOG.exception("Chat archive %s failed", job.get("event_id"))
                results.append(self.store.finish_chat_archive(
                    job["id"], status="failed", error="unexpected error",
                    next_attempt_at=self._later(self.retry_base_seconds), attempted=True,
                ))
        return results

    def _now(self) -> datetime:
        current = self.clock()
        if not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("Archive clock must be timezone-aware")
        return current.astimezone(timezone.utc)

    def _enqueue(self):
        coordination_id = self._coordination_chat_id()
        for delivery in self.store.succeeded_report_deliveries():
            event_id = delivery.get("event_id")
            if not isinstance(event_id, str) or not event_id.strip():
                continue
            report = self.reports.read_report(event_id)
            if report is None or not report.get("id"):
                continue
            binding = self._event_chat(event_id)
            if binding is None:
                LOG.info("No working chat for delivered event %s", event_id)
                continue
            chat_id = binding["telegram_chat_id"]
            if type(chat_id) is not int or chat_id >= 0:
                continue
            if binding["kind"] == ChatKind.COORDINATION.value or chat_id == coordination_id:
                LOG.warning("Refusing to archive coordination chat %s", chat_id)
                continue
            existing = self.store.get_chat_archive(event_id)
            if existing is not None and existing["status"] == "archived":
                continue
            self.store.ensure_chat_archive(event_id=event_id.strip(), telegram_chat_id=chat_id)

    def _coordination_chat_id(self):
        try:
            binding = self.store.get(ChatKind.COORDINATION, "")
        except NotFound:
            return None
        chat_id = binding.get("telegram_chat_id")
        if type(chat_id) is not int or chat_id >= 0:
            return None
        return chat_id

    def _event_chat(self, event_id):
        try:
            binding = self.store.get(ChatKind.EVENT, event_id)
        except NotFound:
            return None
        if binding.get("kind") != ChatKind.EVENT.value:
            return None
        if binding.get("scope_id") != event_id:
            return None
        return binding

    def _archive(self, job) -> dict:
        if job["status"] == "archived":
            return job
        if not self._ready(job):
            return self.store.finish_chat_archive(
                job["id"], status="failed", error="archive preconditions failed",
                next_attempt_at=self._later(self.retry_base_seconds), attempted=False,
            )
        flags = {
            "invites_revoked": bool(job["invites_revoked"]),
            "pending_requests_processed": bool(job["pending_requests_processed"]),
            "permissions_restricted": bool(job["permissions_restricted"]),
            "reminders_stopped": bool(job["reminders_stopped"]),
        }
        try:
            ok, error, operator = self._revoke_invites(job)
            if ok:
                flags["invites_revoked"] = True
            elif operator:
                return self._awaiting(job, error, flags)
            elif not ok:
                return self._retry(job, error, flags)
            ok, error, operator = self._decline_requests(job)
            if ok:
                flags["pending_requests_processed"] = True
            elif operator:
                return self._awaiting(job, error, flags)
            elif not ok:
                return self._retry(job, error, flags)
            ok, error, operator = self._restrict_chat(job)
            if ok:
                flags["permissions_restricted"] = True
            elif operator:
                return self._awaiting(job, error, flags)
            elif not ok:
                return self._retry(job, error, flags)
            self.store.cancel_reminder_jobs_for_event(job["event_id"], error="event chat archived")
            flags["reminders_stopped"] = True
        except TelegramError as exc:
            delay = exc.retry_after if exc.status == 429 and exc.retry_after > 0 else min(
                3600, self.retry_base_seconds * (2 ** job["attempts"]),
            )
            if exc.status in OPERATOR_STATUSES:
                return self._awaiting(job, str(exc.status), flags, delay=delay)
            return self._retry(job, str(exc.status), flags, delay=delay)
        return self.store.finish_chat_archive(
            job["id"], status="archived", error=None, attempted=True,
            **flags,
        )

    def _ready(self, job) -> bool:
        delivery = self.store.get_report_delivery(job["event_id"])
        if delivery is None or delivery["status"] != "succeeded":
            return False
        report = self.reports.read_report(job["event_id"])
        if report is None or not report.get("id"):
            return False
        binding = self._event_chat(job["event_id"])
        if binding is None:
            return False
        if binding["telegram_chat_id"] != job["telegram_chat_id"]:
            return False
        if binding["kind"] == ChatKind.COORDINATION.value:
            return False
        if job["telegram_chat_id"] == self._coordination_chat_id():
            return False
        return True

    def _revoke_invites(self, job) -> tuple[bool, str | None, bool]:
        if job["invites_revoked"]:
            return True, None, False
        chat_id = job["telegram_chat_id"]
        links = set(self.store.list_active_invite_links(chat_id))
        try:
            chat = object_value(self.bot.get_chat(chat_id))
        except TelegramError as exc:
            if exc.status in OPERATOR_STATUSES:
                return False, "cannot read chat invite links", True
            if exc.status in RETRY_STATUSES:
                raise
            chat = {}
        link = chat.get("invite_link")
        if isinstance(link, str) and link.startswith("https://t.me/+"):
            links.add(link)
        for invite in links:
            try:
                self.bot.revoke_chat_invite_link(chat_id, invite)
            except TelegramError as exc:
                if exc.status in OPERATOR_STATUSES:
                    return False, "cannot revoke invite links", True
                if exc.status == 400 and _description_has(exc, _INVITE_GONE_TOKENS):
                    self.store.mark_invite_revoked(chat_id, invite)
                    continue
                if exc.status == 400:
                    return False, "revokeChatInviteLink rejected", True
                raise
            self.store.mark_invite_revoked(chat_id, invite)
        return True, None, False

    def _decline_requests(self, job) -> tuple[bool, str | None, bool]:
        if job["pending_requests_processed"]:
            return True, None, False
        chat_id = job["telegram_chat_id"]
        for row in self.store.list_open_join_requests(chat_id):
            try:
                self.bot.decline_chat_join_request(chat_id, row["telegram_user_id"])
            except TelegramError as exc:
                if exc.status in OPERATOR_STATUSES:
                    return False, "cannot decline join requests", True
                if exc.status == 400 and _description_has(exc, _JOIN_REQUEST_GONE_TOKENS):
                    pass
                elif exc.status == 400:
                    return False, "declineChatJoinRequest rejected", True
                else:
                    raise
            self.store.finish_join_request(row["update_id"], status="succeeded")
        return True, None, False

    def _restrict_chat(self, job) -> tuple[bool, str | None, bool]:
        if job["permissions_restricted"]:
            return True, None, False
        binding = self._event_chat(job["event_id"])
        bot_id = binding["bot_id"] if binding is not None else None
        if type(bot_id) is not int or bot_id <= 0:
            return False, "bot id is missing", True
        try:
            member = object_value(self.bot.get_chat_member(job["telegram_chat_id"], bot_id))
        except TelegramError as exc:
            if exc.status in OPERATOR_STATUSES:
                return False, "cannot inspect bot rights", True
            raise
        if not _can_restrict(member):
            return False, "bot cannot restrict members", True
        try:
            self.bot.set_chat_permissions(job["telegram_chat_id"], CLOSED_PERMISSIONS)
        except TelegramError as exc:
            if exc.status in OPERATOR_STATUSES:
                return False, "insufficient rights to restrict chat", True
            if exc.status == 400:
                return self._restrict_from_bad_request(job, exc)
            raise
        return True, None, False

    def _restrict_from_bad_request(self, job, exc) -> tuple[bool, str | None, bool]:
        description = exc.description.upper() if isinstance(getattr(exc, "description", ""), str) else ""
        if "CHAT_NOT_MODIFIED" in description:
            if self._permissions_already_closed(job["telegram_chat_id"]):
                return True, None, False
            return False, "chat permissions unchanged and still open", True
        if any(token in description for token in (
            "NOT ENOUGH RIGHTS", "HAVE NO RIGHTS", "CHAT_ADMIN_REQUIRED",
        )):
            return False, "insufficient rights to restrict chat", True
        if any(token in description for token in (
            "CHAT NOT FOUND", "CHAT_NOT_FOUND", "PEER_ID_INVALID",
        )):
            return False, "chat is unavailable", True
        return False, "setChatPermissions rejected", True

    def _permissions_already_closed(self, chat_id) -> bool:
        try:
            chat = object_value(self.bot.get_chat(chat_id))
        except TelegramError:
            return False
        permissions = chat.get("permissions")
        if not isinstance(permissions, dict):
            return False
        return all(permissions.get(key) is False for key in CLOSED_PERMISSIONS)

    def _awaiting(self, job, error, flags, delay=None) -> dict:
        wait = delay if delay is not None else min(3600, self.retry_base_seconds * 8)
        return self.store.finish_chat_archive(
            job["id"], status="awaiting_operator", error=error,
            next_attempt_at=self._later(wait), attempted=True, **flags,
        )

    def _retry(self, job, error, flags, delay=None) -> dict:
        wait = delay if delay is not None else min(
            3600, self.retry_base_seconds * (2 ** job["attempts"]),
        )
        done = sum(1 for value in flags.values() if value)
        status = "partially_archived" if done else "failed"
        return self.store.finish_chat_archive(
            job["id"], status=status, error=error,
            next_attempt_at=self._later(wait), attempted=True, **flags,
        )

    def _later(self, seconds: int) -> str:
        return utc_stamp(self._now() + timedelta(seconds=max(1, seconds)))


def _error_text(exc) -> str:
    text = getattr(exc, "description", "")
    return text.upper() if isinstance(text, str) else ""


def _description_has(exc, tokens) -> bool:
    description = _error_text(exc)
    return exc.status == 400 and any(token in description for token in tokens)
