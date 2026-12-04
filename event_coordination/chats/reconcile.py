"""Compare known Telegram members with live U2 access. Does not poll getUpdates."""

import logging
from time import monotonic

from ..bot.telegram import TelegramError, object_value
from ..errors import Conflict, NotFound
from ..identity.chat_access import ChatKind
from .directory import chat_from_binding

LOG = logging.getLogger(__name__)


class MembershipReconciler:
    def __init__(self, store, access, revocation, *, interval=3600):
        self.store = store
        self.access = access
        self.revocation = revocation
        self.bot = revocation.bot
        self.interval = interval if type(interval) is int and interval > 0 else 0
        self._next = 0.0

    def maybe_run(self):
        """Run when the interval has elapsed. Safe to call from the U3 poll loop."""
        if self.interval <= 0:
            return []
        now = monotonic()
        if now < self._next:
            return []
        try:
            return self.reconcile()
        except Exception:
            LOG.exception("Membership reconciliation failed")
            return []
        finally:
            self._next = monotonic() + self.interval

    def reconcile(self) -> list[dict]:
        results = []
        for binding in self.store.list_bindings():
            try:
                results.extend(self._reconcile_binding(binding))
            except Exception:
                LOG.exception(
                    "Membership reconciliation failed for chat %s",
                    binding.get("telegram_chat_id"),
                )
                sender = binding.get("bot_id")
                if type(sender) is not int or sender <= 0:
                    continue
                results.append(self._record(
                    binding["telegram_chat_id"], sender,
                    allowed=False, action="skip", status="failed", error="chat check failed",
                ))
        return results

    def _reconcile_binding(self, binding) -> list[dict]:
        chat = chat_from_binding(binding)
        if chat is None:
            return []
        members = [
            sender for sender in self.store.list_known_members(binding["telegram_chat_id"])
            if sender != binding["bot_id"]
        ]
        if self.store.archive_blocks_joins(binding["telegram_chat_id"]):
            return [
                self._apply(binding, sender, True, "keep")
                for sender in members
            ]
        plans = []
        current = None
        try:
            protected = self._protected_ids(binding)
            for sender in members:
                current = sender
                allowed = self.access.can_access_sender(sender, chat.kind, chat.scope_id) is True
                action = self._action(allowed, chat, sender, protected)
                plans.append((sender, allowed, action))
        except Exception:
            results = []
            if current is not None:
                results.append(self._record(
                    binding["telegram_chat_id"], current,
                    allowed=False, action="skip", status="failed", error="access check failed",
                ))
            return results
        applied = []
        for sender, allowed, action in plans:
            try:
                applied.append(self._apply(binding, sender, allowed, action))
            except Exception:
                LOG.exception("Reconciliation apply failed for %s", sender)
                applied.append(self._record(
                    binding["telegram_chat_id"], sender,
                    allowed=allowed, action="skip", status="failed", error="unexpected error",
                ))
        return applied

    def _action(self, allowed, chat, sender, protected) -> str:
        if allowed:
            return "keep"
        if chat.kind == ChatKind.COORDINATION:
            if protected is None:
                return "skip"
            if sender in protected:
                return "protect"
        return "revoke"

    def _protected_ids(self, binding) -> set[int] | None:
        protected = {binding["bot_id"]}
        if binding["kind"] != ChatKind.COORDINATION.value:
            return protected
        try:
            rows = self.bot.get_chat_administrators(binding["telegram_chat_id"])
        except TelegramError:
            return None
        if not isinstance(rows, list):
            return None
        for row in rows:
            user_id = object_value(object_value(row).get("user")).get("id")
            if type(user_id) is int and user_id > 0:
                protected.add(user_id)
        return protected

    def _apply(self, binding, sender, allowed, action) -> dict:
        record = self.store.begin_reconciliation(
            telegram_chat_id=binding["telegram_chat_id"],
            telegram_user_id=sender,
            allowed=allowed,
            action=action,
        )
        if action != "revoke":
            status = "failed" if action == "skip" else "succeeded"
            error = "protection list unavailable" if action == "skip" else None
            return self.store.finish_reconciliation(record["id"], status=status, error=error)
        latest = self.store.latest_revocation(binding["telegram_chat_id"], sender)
        if latest is not None and latest["status"] == "succeeded":
            return self.store.finish_reconciliation(record["id"], status="succeeded")
        try:
            revoked = self.revocation.revoke(
                kind=binding["kind"],
                scope_id=binding["scope_id"],
                telegram_user_id=sender,
                reason="membership reconciliation",
            )
        except Conflict:
            return self.store.finish_reconciliation(record["id"], status="failed", error="access restored")
        except NotFound as exc:
            return self.store.finish_reconciliation(record["id"], status="failed", error=str(exc))
        except TelegramError as exc:
            return self.store.finish_reconciliation(record["id"], status="failed", error=str(exc.status))
        if revoked["status"] != "succeeded":
            return self.store.finish_reconciliation(
                record["id"], status="failed", error=revoked.get("error"),
            )
        return self.store.finish_reconciliation(record["id"], status="succeeded")

    def _record(self, chat_id, sender, *, allowed, action, status, error=None) -> dict:
        record = self.store.begin_reconciliation(
            telegram_chat_id=chat_id,
            telegram_user_id=sender,
            allowed=allowed,
            action=action,
        )
        return self.store.finish_reconciliation(record["id"], status=status, error=error)
