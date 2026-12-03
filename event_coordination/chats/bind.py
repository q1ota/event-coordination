"""Bind a coordinator-created Telegram supergroup to an internal object."""

from .store import ChatStore
from .telegram import GroupBot


class ChatBinder:
    def __init__(self, store: ChatStore, bot: GroupBot):
        self.store = store
        self.bot = bot

    def inspect(self, chat_id):
        return self.bot.require_bindable(chat_id)

    def bind(self, *, kind, scope_id, chat_id) -> dict:
        inspection = self.bot.require_bindable(chat_id)
        return self.store.bind(
            kind=kind,
            scope_id=scope_id,
            telegram_chat_id=inspection.chat_id,
            title=inspection.title,
            bot_id=inspection.bot_id,
        )
