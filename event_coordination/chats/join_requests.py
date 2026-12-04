"""Handle Telegram chat_join_request updates. Does not poll getUpdates."""

from dataclasses import dataclass

from ..bot.telegram import TelegramError, object_value
from .directory import _can_invite, chat_from_binding


@dataclass(frozen=True)
class ParsedJoinRequest:
    update_id: int
    chat_id: int
    user_id: int


def parse_join_request(update) -> ParsedJoinRequest | None:
    if not isinstance(update, dict) or "chat_join_request" not in update:
        return None
    update_id = update.get("update_id")
    if type(update_id) is not int or update_id < 0:
        return None
    request = object_value(update.get("chat_join_request"))
    chat = object_value(request.get("chat"))
    sender = object_value(request.get("from"))
    chat_id = chat.get("id")
    user_id = sender.get("id")
    if type(chat_id) is not int or chat_id >= 0:
        return None
    if type(user_id) is not int or not 0 < user_id < 2**63:
        return None
    return ParsedJoinRequest(update_id, chat_id, user_id)


class JoinRequestHandler:
    """Approve or decline join requests after a fresh U2 access check."""

    def __init__(self, store, access, bot):
        self.store = store
        self.access = access
        self.bot = bot

    def handle(self, update) -> dict | None:
        parsed = parse_join_request(update)
        if parsed is None:
            return None
        existing = self.store.get_join_request(parsed.update_id)
        if existing is not None and existing["status"] == "succeeded":
            return existing
        allowed, decision = self._decide(parsed)
        record = self.store.begin_join_request(
            update_id=parsed.update_id,
            telegram_chat_id=parsed.chat_id,
            telegram_user_id=parsed.user_id,
            allowed=allowed,
            decision=decision,
        )
        if record["status"] == "succeeded":
            return record
        if not self._bot_can_manage(parsed.chat_id):
            return self.store.finish_join_request(
                parsed.update_id, status="failed", error="bot cannot manage join requests",
            )
        allowed, decision = self._decide(parsed)
        if record["decision"] != decision:
            record = self.store.begin_join_request(
                update_id=parsed.update_id,
                telegram_chat_id=parsed.chat_id,
                telegram_user_id=parsed.user_id,
                allowed=allowed,
                decision=decision,
            )
            if record["status"] == "succeeded":
                return record
        try:
            if decision == "approve":
                self.bot.approve_chat_join_request(parsed.chat_id, parsed.user_id)
            else:
                self.bot.decline_chat_join_request(parsed.chat_id, parsed.user_id)
        except TelegramError as exc:
            failed = self.store.finish_join_request(
                parsed.update_id, status="failed", error=str(exc.status),
            )
            if exc.status in {0, 429} or exc.status >= 500:
                raise
            return failed
        return self.store.finish_join_request(parsed.update_id, status="succeeded")

    def _decide(self, parsed: ParsedJoinRequest) -> tuple[bool, str]:
        if self.store.archive_blocks_joins(parsed.chat_id):
            return False, "decline"
        binding = self.store.get_by_telegram_chat_id(parsed.chat_id)
        chat = chat_from_binding(binding) if binding else None
        if chat is None:
            return False, "decline"
        allowed = self.access.can_access_sender(parsed.user_id, chat.kind, chat.scope_id) is True
        return allowed, "approve" if allowed else "decline"

    def _bot_can_manage(self, chat_id: int) -> bool:
        binding = self.store.get_by_telegram_chat_id(chat_id)
        if binding is None:
            return True
        try:
            member = object_value(self.bot.get_chat_member(chat_id, binding["bot_id"]))
        except TelegramError:
            return False
        return _can_invite(member)
