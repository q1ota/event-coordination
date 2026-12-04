"""ChatDirectory adapter over the T16 group registry. Does not poll getUpdates."""

from ..bot.model import Chat
from ..bot.telegram import TelegramError, object_value
from ..errors import NotFound, ValidationError
from ..identity.chat_access import ChatKind
from .store import ChatStore


def chat_from_binding(row) -> Chat | None:
    """Return a Chat only for a complete, well-formed binding."""
    try:
        kind = ChatKind(row["kind"])
    except (KeyError, TypeError, ValueError):
        return None
    title = row["title"]
    scope_id = row["scope_id"]
    chat_id = row["telegram_chat_id"]
    bot_id = row["bot_id"]
    if type(chat_id) is not int or chat_id >= 0:
        return None
    if type(bot_id) is not int or bot_id <= 0:
        return None
    if not isinstance(title, str) or not title.strip():
        return None
    if not isinstance(scope_id, str) or scope_id != scope_id.strip():
        return None
    if kind == ChatKind.COORDINATION:
        if scope_id:
            return None
    elif not scope_id:
        return None
    return Chat(kind=kind, scope_id=scope_id, title=title.strip())


def _can_invite(member) -> bool:
    status = member.get("status")
    if status == "creator":
        return True
    return status == "administrator" and member.get("can_invite_users") is True


def _can_restrict(member) -> bool:
    status = member.get("status")
    if status == "creator":
        return True
    return status == "administrator" and member.get("can_restrict_members") is True


class BoundChatDirectory:
    """Registered Telegram groups for the U3 trusted process."""

    def __init__(self, store: ChatStore, access, bot=None):
        self.store = store
        self.access = access
        self.bot = bot

    def list_chats(self):
        chats = []
        for row in self.store.list_bindings():
            chat = chat_from_binding(row)
            if chat is not None:
                chats.append(chat)
        return chats

    def join_url(self, sender, chat) -> str | None:
        """Recheck U2 access and issue a join-request invite. Never polls getUpdates."""
        if type(sender) is not int or sender <= 0 or not isinstance(chat, Chat):
            return None
        if not self.access.can_access_sender(sender, chat.kind, chat.scope_id):
            return None
        try:
            binding = self.store.get(chat.kind, chat.scope_id)
        except (NotFound, ValidationError):
            return None
        if chat_from_binding(binding) is None or self.bot is None:
            return None
        if self.store.archive_blocks_joins(binding["telegram_chat_id"]):
            return None
        try:
            member = object_value(self.bot.get_chat_member(
                binding["telegram_chat_id"], binding["bot_id"],
            ))
            if not _can_invite(member):
                return None
            if not self.access.can_access_sender(sender, chat.kind, chat.scope_id):
                return None
            if self.store.archive_blocks_joins(binding["telegram_chat_id"]):
                return None
            result = self.bot.create_chat_invite_link(
                binding["telegram_chat_id"], creates_join_request=True,
            )
        except TelegramError as exc:
            raise ValueError("Invitation is temporarily unavailable") from exc
        link = result.get("invite_link") if isinstance(result, dict) else None
        if not isinstance(link, str) or not link.startswith("https://t.me/+"):
            raise ValueError("Telegram did not return a join-request invitation")
        if not isinstance(result, dict) or result.get("creates_join_request") is not True:
            raise ValueError("Telegram did not confirm that the invitation requires a join request")
        if not self.access.can_access_sender(sender, chat.kind, chat.scope_id):
            return None
        if self.store.archive_blocks_joins(binding["telegram_chat_id"]):
            return None
        self.store.record_invite_link(
            binding["telegram_chat_id"], link, creates_join_request=True,
        )
        return link
