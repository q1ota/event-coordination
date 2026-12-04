"""Remove a user from a bound Telegram group after a live U2 access check."""

from ..bot.telegram import TelegramError, object_value
from ..errors import Conflict, NotFound
from ..validation import text
from .directory import _can_restrict, chat_from_binding

_ABSENT_TOKENS = ("USER_NOT_PARTICIPANT",)


class MembershipRevocation:
    def __init__(self, store, access, bot, profiles):
        self.store = store
        self.access = access
        self.bot = bot
        self.profiles = profiles

    def revoke(self, *, kind, scope_id, reason, user_id=None, telegram_user_id=None) -> dict:
        reason = text(reason, "reason", 4000)
        binding = self.store.get(kind, scope_id)
        chat = chat_from_binding(binding)
        if chat is None:
            raise NotFound("Chat binding not found")
        sender = self._telegram_user_id(user_id, telegram_user_id)
        if self._has_access(sender, chat):
            raise Conflict("User still has access")
        record = self.store.begin_revocation(
            telegram_chat_id=binding["telegram_chat_id"],
            telegram_user_id=sender,
            reason=reason,
        )
        if self._has_access(sender, chat):
            return self.store.finish_revocation(record["id"], status="failed", error="access restored")
        if not self._bot_can_restrict(binding):
            return self.store.finish_revocation(
                record["id"], status="failed", error="bot cannot restrict members",
            )
        if self._has_access(sender, chat):
            return self.store.finish_revocation(record["id"], status="failed", error="access restored")
        try:
            self._ban(binding["telegram_chat_id"], sender)
            if self._has_access(sender, chat):
                self._unban(binding["telegram_chat_id"], sender)
                return self.store.finish_revocation(record["id"], status="failed", error="access restored")
            self._unban(binding["telegram_chat_id"], sender)
        except TelegramError as exc:
            failed = self.store.finish_revocation(record["id"], status="failed", error=str(exc.status))
            if exc.status in {0, 429} or exc.status >= 500:
                raise
            return failed
        return self.store.finish_revocation(record["id"], status="succeeded")

    def _telegram_user_id(self, user_id, telegram_user_id) -> int:
        if user_id is not None:
            if not isinstance(user_id, str) or not user_id.strip():
                raise NotFound("User not found")
            try:
                profile = self.profiles.get_profile(user_id)
            except ValueError as exc:
                raise NotFound("User not found") from exc
            sender = profile.telegram_user_id
            if type(sender) is not int or sender <= 0:
                raise NotFound("User not found")
            if telegram_user_id is not None and telegram_user_id != sender:
                raise NotFound("User not found")
            return sender
        if type(telegram_user_id) is not int or telegram_user_id <= 0:
            raise NotFound("User not found")
        return telegram_user_id

    def _has_access(self, sender, chat) -> bool:
        return self.access.can_access_sender(sender, chat.kind, chat.scope_id) is True

    def _bot_can_restrict(self, binding) -> bool:
        try:
            member = object_value(self.bot.get_chat_member(binding["telegram_chat_id"], binding["bot_id"]))
        except TelegramError:
            return False
        return _can_restrict(member)

    def _ban(self, chat_id, user_id):
        try:
            self.bot.ban_chat_member(chat_id, user_id)
        except TelegramError as exc:
            if _already_absent(exc):
                return
            raise

    def _unban(self, chat_id, user_id):
        try:
            self.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
        except TelegramError as exc:
            if _already_absent(exc):
                return
            raise


def _description(exc) -> str:
    text = getattr(exc, "description", "")
    return text.upper() if isinstance(text, str) else ""


def _already_absent(exc) -> bool:
    return exc.status == 400 and any(token in _description(exc) for token in _ABSENT_TOKENS)
